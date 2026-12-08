"""Bounded owner review projection over published opportunities, watchlist, and decision journal."""

from collections import Counter
from dataclasses import dataclass

from quant_core.model import digest
from quant_core.monitoring_contracts import utc_milliseconds

from . import native_card_ui as ui
from . import v6_visual_ui as v6
from .client05_cards import (
    HARD_BREAK,
    SIMULATION,
    _actions,
    _bounded_card,
    _button,
    _fingerprint,
    _select,
    _t,
    _time,
)
from .facade import BridgeError, card_evidence
from .feishu_card import SIGNAL
from .market_summary_view import translate_summary_reason
from .opportunity_watchlist import ATTENTION_STATES, RAW_TO_ATTENTION

HORIZON_LABELS = {
    "INTRADAY": "日内",
    "SWING_SHORT": "短波段",
    "SWING_MEDIUM": "中波段",
}


def _strategy_zh(strategy: str | None) -> str:
    if not strategy:
        return "策略未标注"
    if strategy == "B2_TREND_SETUP_V1":
        return "基础趋势"
    return SIGNAL.get(strategy, strategy)


def _horizon_zh(horizon: str | None) -> str:
    if not horizon:
        return "周期未标注"
    return HORIZON_LABELS.get(horizon, horizon)

PAGE_SIZE = 5
JOURNAL_PAGE_SIZE = 6
HISTORY_LIMIT = 50
LABELS = {
    "DISCOVERED": ("secondary", "已发现"), "OBSERVING": ("warn", "观察"),
    "CONFIRMED": ("gain", "行情确认"), "INVALID": ("stop", "失效"),
    "EXPIRED": ("warn", "到期"), "CLOSED": ("secondary", "已归档"),
}
ATTENTION = {"WATCH": "已关注", "SKIP": "已跳过", "INTENDED_ACTION": "已记人工意向"}
ATTENTION_LABELS = {
    "UNTRACKED": "未关注",
    "FOLLOWED": "已关注",
    "SKIPPED": "已跳过",
    "INTENDED_ACTION": "已记人工意向（非成交）",
}
JOURNAL_SOURCES = {
    "WATCHLIST_ATTENTION": "人工关注/意向（非交易所成交）",
    "MANUAL_JOURNAL": "人工交易日志（OWNER_MANUAL_REPORTED）",
    "EXCHANGE_OBSERVATION": "交易所只读观测（LAYER2）",
    "PROSPECTIVE_SCORECARD": "前瞻评分卡（假设观察，非实盘盈亏）",
    "VERIFIED_AI_ADVISORY": "已核验 AI 研判回执",
}
JOURNAL_ACTION_LABELS = {
    "WATCH": "关注",
    "SKIP": "跳过",
    "INTENDED_ACTION": "记录人工意向（非成交）",
    "UNDO": "撤销关注状态",
    "TRADE_OPEN": "手工开仓记录",
    "TRADE_ADD": "手工加仓记录",
    "TRADE_AMEND": "手工修改计划",
    "TRADE_PARTIAL_CLOSE": "手工部分平仓",
    "TRADE_CLOSE": "手工平仓记录",
    "TRADE_NOTE": "手工交易备注",
    "TRADE_VOID": "手工记录作废",
    "VERIFIED_AI": "AI 核验完成",
    "EXCHANGE_FILL": "交易所成交观测",
    "SCORECARD_OBSERVATION": "假设前瞻观察",
}


def lifecycle(card, now_ms, delivered_status=None):
    episode = card.get("episode") or {}
    state = delivered_status or card.get("market_status")
    if state == "SUPERSEDED":
        return "CLOSED"
    if (state == "EXPIRED" or {"EPISODE_EXPIRED", "TRIGGER_DEADLINE_PASSED"}.intersection(card.get("reasons") or ())):
        return "EXPIRED"
    if state == "INVALID" or card.get("episode_state") == "INVALID":
        return "INVALID"
    expires = episode.get("expires_at_ms")
    if type(expires) is int and now_ms >= expires:
        return "EXPIRED"
    if state == "EXECUTABLE":
        return "CONFIRMED"
    if state == "WATCH" or card.get("episode_state") in ("CANDIDATE", "TRIGGERED"):
        return "OBSERVING"
    return "DISCOVERED"


@dataclass(frozen=True, slots=True)
class OpportunityEntry:
    episode_id: str
    card: dict
    lifecycle: str
    attention: str | None
    updated_ms: int
    attention_state: str = "UNTRACKED"


@dataclass(frozen=True, slots=True)
class DecisionJournalItem:
    timestamp_ms: int
    episode_id: str | None
    symbol: str
    action: str
    source: str
    provenance_label: str
    note: str = ""
    ref_id: str | None = None


def project_center(
    facade,
    watchlist,
    symbols,
    now_ms,
    *,
    symbol=None,
    delivered_status=None,
    lifecycle_filter=None,
    attention_filter=None,
):
    """Current published episodes plus up to 50 historical attention records."""
    if lifecycle_filter is not None and lifecycle_filter not in LABELS:
        raise BridgeError("CLIENT07_CENTER_ARGUMENT")
    if attention_filter is not None and attention_filter not in ATTENTION_STATES:
        raise BridgeError("CLIENT07_CENTER_ARGUMENT")
    attention = {row.episode_id: row for row in watchlist.entries(symbol=symbol, limit=HISTORY_LIMIT)}
    current = {}
    for card in facade.latest_cards(symbol):
        episode_id = card.get("episode_id")
        if episode_id and card["symbol"] in symbols and card_evidence(card) == "GENUINE" and not card.get("historical_demo"):
            current[episode_id] = card
    for episode_id, row in attention.items():
        if episode_id not in current:
            try:
                card = facade.card_detail(row.source_card_id)
            except BridgeError as error:
                if error.code != "NOT_FOUND":
                    raise
                continue
            if (card.get("episode_id") == episode_id and card["symbol"] == row.symbol and row.symbol in symbols
                    and card_evidence(card) == "GENUINE" and not card.get("historical_demo")):
                current[episode_id] = card
    entries = []
    for episode_id, card in current.items():
        row = attention.get(episode_id)
        status = delivered_status(episode_id) if delivered_status else None
        market_state = lifecycle(card, now_ms, delivered_status=status)
        if hasattr(watchlist, "effective_attention"):
            att_state, att_utc = watchlist.effective_attention(episode_id)
        else:
            att_state = RAW_TO_ATTENTION[row.state if row else None]
            att_utc = row.updated_utc if row else None
        raw_att = None if att_state == "UNTRACKED" else (row.state if row else None)
        updated_ms = max(card["evaluated_ms"], utc_milliseconds(att_utc) if att_utc else 0)
        entry = OpportunityEntry(episode_id, card, market_state, raw_att, updated_ms, att_state)
        if lifecycle_filter is not None and entry.lifecycle != lifecycle_filter:
            continue
        if attention_filter is not None and entry.attention_state != attention_filter:
            continue
        entries.append(entry)
    return tuple(sorted(entries, key=lambda entry: (-entry.updated_ms, entry.episode_id)))


def center_binding(entries, symbol, *, lifecycle_filter=None, attention_filter=None):
    payload = [
        "CLIENT07_OPPORTUNITY_CENTER",
        symbol,
        [(entry.episode_id, entry.card["card_id"], entry.lifecycle, entry.attention, entry.updated_ms) for entry in entries],
    ]
    if lifecycle_filter is not None or attention_filter is not None:
        payload.extend((lifecycle_filter, attention_filter))
    return digest(payload)


def opportunity_detail(facade, watchlist, entry, now_ms, *, manual_advisories):
    timeline, current, _ = opportunity_detail_v2(facade, watchlist, entry, now_ms, manual_advisories=manual_advisories)
    return tuple((stamp, label) for stamp, label, _ in timeline), current


def opportunity_detail_v2(facade, watchlist, entry, now_ms, *, manual_advisories):
    """Return bounded provenance timeline, current verified AI, and historical/stale AI separately."""
    history = facade.episode_history(entry.episode_id, limit=6)
    cards = [card for card in history if card_evidence(card) == "GENUINE" and not card.get("historical_demo")]
    if not cards or cards[-1]["card_id"] != entry.card["card_id"]:
        cards = sorted({card["card_id"]: card for card in (*cards, entry.card)}.values(),
                       key=lambda card: (card["evaluated_ms"], card["card_id"]))[-6:]
    timeline = []
    for idx, card in enumerate(cards, 1):
        lc = lifecycle(card, card["evaluated_ms"])
        timeline.append((card["evaluated_ms"], f"{LABELS[lc][1]} (R{idx})", "MARKET_PUBLICATION"))
    if hasattr(watchlist, "attention_events"):
        for ev in watchlist.attention_events(entry.episode_id, limit=6):
            label = JOURNAL_ACTION_LABELS.get(ev["action"], ev["action"])
            timeline.append((utc_milliseconds(ev["timestamp_utc"]), label, "WATCHLIST_ATTENTION"))
    else:
        for att in watchlist.history(entry.episode_id, limit=3):
            timeline.append((utc_milliseconds(att.updated_utc), ATTENTION[att.state], "WATCHLIST_ATTENTION"))
    bound = {card["card_id"]: card for card in cards}
    advisories = list(manual_advisories(bound.keys()))
    for card in cards:
        _, advisory, public = watchlist.details(card)
        if public and advisory is not None:
            advisories.append(advisory)
    current_pub = (entry.card.get("evaluation_receipt") or {}).get("source_publication_sha256")
    current_verified = []
    historical_verified = []
    for advisory in advisories:
        card = bound.get(advisory.source_card_id)
        if card is None:
            continue
        card_pub = (card.get("evaluation_receipt") or {}).get("source_publication_sha256")
        adv_ms = utc_milliseconds(advisory.generated_utc)
        if not (advisory.verification_status == "VERIFIED" and card["evaluated_ms"] <= adv_ms <= now_ms):
            continue
        if (advisory.source_card_id == entry.card["card_id"]
                and advisory.core_market_status == entry.card["market_status"]
                and advisory.source_publication_sha256 == current_pub
                and entry.lifecycle not in ("INVALID", "EXPIRED", "CLOSED")):
            current_verified.append(advisory)
            timeline.append((adv_ms, f"AI 核验 ({advisory.routing_tier})", "VERIFIED_AI_ADVISORY"))
        elif advisory.source_publication_sha256 == card_pub:
            historical_verified.append(advisory)
            timeline.append((adv_ms, f"历史 AI ({advisory.routing_tier})", "VERIFIED_AI_ADVISORY"))
    expires = (entry.card.get("episode") or {}).get("expires_at_ms")
    if entry.lifecycle == "EXPIRED" and type(expires) is int and expires <= now_ms:
        timeline.append((expires, "机会到期", "MARKET_LIFECYCLE"))
    current_adv = max(current_verified, key=lambda adv: utc_milliseconds(adv.generated_utc), default=None)
    historical_adv = max(historical_verified, key=lambda adv: utc_milliseconds(adv.generated_utc), default=None)
    deduped = sorted(set(timeline), key=lambda row: (-row[0], row[1], row[2]))[:8]
    return tuple(deduped), current_adv, historical_adv


def _entry_caption(entry, *, show_evidence=False):
    card = entry.card
    episode, plan = card.get("episode") or {}, card.get("plan") or {}
    role, label = LABELS[entry.lifecycle]
    direction = {"LONG": "做多", "SHORT": "做空"}.get(plan.get("direction") or episode.get("direction"))
    strategy = card.get("strategy_id") or episode.get("family")
    if strategy == "B2_TREND_SETUP_V1":
        strategy = "B2 基础趋势"
    horizon = card.get("horizon_lane") or episode.get("horizon_lane")
    status = ui.colored(label, role)
    name = " · ".join(filter(None, (_t(card["symbol"]), direction, status)))
    att_text = ATTENTION.get(entry.attention) if entry.attention else (
        ATTENTION_LABELS["UNTRACKED"] if show_evidence else None
    )
    meta = " · ".join(filter(None, (
        _t(strategy) if strategy else None,
        _t(horizon) if horizon else None,
        att_text,
        _time(entry.updated_ms),
        f"证据 {_fingerprint(card.get('card_id'))}" if show_evidence and card.get("card_id") else None,
    )))
    return ui.caption(f"**{name}**{HARD_BREAK}{meta}")


def render_center(
    entries,
    *,
    symbols,
    symbol=None,
    page=0,
    detail=None,
    timeline=(),
    advisory=None,
    historical_advisory=None,
    action=None,
    notice=None,
    simulation=False,
    lifecycle_filter=None,
    attention_filter=None,
    all_entries_for_counts=None,
    allow_attention_actions=False,
    v6_nav=False,
):
    counted = all_entries_for_counts if all_entries_for_counts is not None else entries
    count = Counter(entry.lifecycle for entry in counted)
    pages = max(1, (len(entries) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, pages - 1)
    show = entries[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    lifecycle_tiles = [
        v6.inline_chip(label, count[key], role if count[key] else "secondary", tinted=False)
        for key, (role, label) in LABELS.items()
    ]
    body = [
        v6.section("机会生命周期", "track"),
        v6.metrics(*lifecycle_tiles[:3]),
        v6.metrics(*lifecycle_tiles[3:]),
    ]
    if notice:
        body.append(v6.callout(_t(notice), "warn", icon="watch"))
    if action:
        body.append(_select([("ALL", "全部"), *((item, item) for item in symbols)], symbol or "ALL",
                            action("filter"), disabled=simulation))
        if v6_nav:
            body.append(_actions(
                _select([("ALL", "全部周期状态"), *((k, v[1]) for k, v in LABELS.items())],
                        lifecycle_filter or "ALL", action("filter_lifecycle"), disabled=simulation),
                _select([("ALL", "全部关注状态"), *((k, v) for k, v in ATTENTION_LABELS.items())],
                        attention_filter or "ALL", action("filter_attention"), disabled=simulation),
            ))
    if detail:
        detail_card = detail.card
        detail_episode, detail_plan = detail_card.get("episode") or {}, detail_card.get("plan") or {}
        detail_direction = {"LONG": "做多", "SHORT": "做空"}.get(
            detail_plan.get("direction") or detail_episode.get("direction")
        )
        detail_strategy = _strategy_zh(detail_card.get("strategy_id") or detail_episode.get("family"))
        detail_horizon = _horizon_zh(detail_card.get("horizon_lane") or detail_episode.get("horizon_lane"))
        body.append(v6.timeline_item(
            LABELS[detail.lifecycle][1],
            " · ".join(filter(None, (detail_card["symbol"], detail_direction))),
            " · ".join(filter(None, (_t(detail_strategy), _t(detail_horizon),
                                     ATTENTION_LABELS.get(detail.attention_state, "未关注"),
                                     _time(detail.updated_ms),
                                     f"证据 {_fingerprint(detail_card.get('card_id'))}" if v6_nav else None))),
            role=LABELS[detail.lifecycle][0],
            icon="long" if detail_direction == "做多" else "short" if detail_direction == "做空" else "inspect",
        ))
        if v6_nav:
            body.append(v6.caption(
                f"人工关注 · {ATTENTION_LABELS.get(detail.attention_state, '未关注')}"
                f" · 证据卡 {_fingerprint(detail.card.get('card_id'))}", icon="track"
            ))
        reasons = detail.card.get("reasons") or []
        if reasons:
            body.append(v6.callout("资格与风险 · " + _t(translate_summary_reason(reasons[0])), "warn", icon="guard"))
        if advisory:
            body.append(v6.callout("最近已核验研判 · " + _time(utc_milliseconds(advisory.generated_utc))
                                   + HARD_BREAK + _t(advisory.grounded_thesis), "primary", icon="ai"))
        elif historical_advisory:
            body.append(v6.callout(
                "历史已核验研判（旧快照 · 非当前） · "
                + _time(utc_milliseconds(historical_advisory.generated_utc))
                + HARD_BREAK + _t(historical_advisory.grounded_thesis), "warn", icon="ai"
            ))
        if allow_attention_actions and action:
            att_btns = [
                _button("关注", action("track", episode=detail.episode_id), icon="track", disabled=simulation),
                _button("跳过", action("skip", episode=detail.episode_id, reason="other"), disabled=simulation),
            ]
            if detail.attention_state != "UNTRACKED":
                att_btns.append(_button("撤销关注", action("undo", episode=detail.episode_id), disabled=simulation))
            body.append(_actions(*att_btns))
        if timeline:
            lines = []
            for row in timeline:
                if len(row) == 3:
                    stamp, label, prov = row
                    lines.append(f"{_time(stamp)} · {_t(label)} · {ui.colored(prov, 'secondary')}")
                else:
                    stamp, label = row
                    lines.append(f"{_time(stamp)} · {label}")
            body.append(v6.panel("事件时间线", "episode_timeline", ui.caption(HARD_BREAK.join(lines)), icon="audit"))
    elif show:
        for entry in show:
            card = entry.card
            episode, plan = card.get("episode") or {}, card.get("plan") or {}
            direction = {"LONG": "做多", "SHORT": "做空"}.get(plan.get("direction") or episode.get("direction"))
            strategy = _strategy_zh(card.get("strategy_id") or episode.get("family"))
            horizon = _horizon_zh(card.get("horizon_lane") or episode.get("horizon_lane"))
            att = ATTENTION_LABELS.get(entry.attention_state, "未关注") if v6_nav else None
            body.append(v6.timeline_item(
                LABELS[entry.lifecycle][1],
                " · ".join(filter(None, (card["symbol"], direction))),
                " · ".join(filter(None, (_t(strategy), _t(horizon), att, _time(entry.updated_ms),
                                         f"证据 {_fingerprint(card.get('card_id'))}" if v6_nav else None))),
                role=LABELS[entry.lifecycle][0],
                icon="long" if direction == "做多" else "short" if direction == "做空" else "inspect",
            ))
            if action:
                body.append(_button("查看详情", action("detail", episode=entry.episode_id),
                                    icon="inspect", compact=True, disabled=simulation))
    else:
        body.append(ui.caption("当前范围无机会记录"))
    if action:
        nav = []
        if detail:
            nav.append(_button("返回列表", action("page", page=page), disabled=simulation))
        elif page:
            nav.append(_button("上一页", action("page", page=page - 1), disabled=simulation))
        if not detail and page + 1 < pages:
            nav.append(_button("下一页", action("page", page=page + 1), disabled=simulation))
        nav.append(_button("市场全景", action("overview"), disabled=simulation))
        body.append(_actions(*nav) if len(nav) > 1 else nav[0])
        if v6_nav:
            v6_btns = [
                _button("决策日志", action("journal"), compact=True, icon="audit", disabled=simulation),
                _button("风控中心", action("risk"), compact=True, icon="guard", disabled=simulation),
            ]
            body.append(_actions(*v6_btns))
            if detail is not None:
                body.append(_button("多周期结构", action("mtf", episode=detail.episode_id),
                                    icon="structure", disabled=simulation))
    title = v6.header("QUANT · 机会中心",
                      SIMULATION if simulation else f"第 {page + 1}/{pages} 页 · 行情与人工关注",
                      icon="track", status=("warn", "模拟验收") if simulation else None,
                      template="blue" if any(count[key] for key in ("DISCOVERED", "OBSERVING", "CONFIRMED")) else "grey")
    return _bounded_card(title, body)


def project_decision_journal(
    *,
    watchlist=None,
    manual_journal=None,
    verified_advisories=(),
    exchange_observations=(),
    scorecard_observations=(),
    symbol=None,
    source_filter=None,
    limit=50,
) -> tuple[DecisionJournalItem, ...]:
    """Build a strictly provenance-separated decision history projection from existing stores.

    Never merges provenance lanes or infers fills, R, win rate, or realized PnL from ideas.
    """
    if source_filter is not None and source_filter not in JOURNAL_SOURCES:
        raise BridgeError("DECISION_JOURNAL_FILTER_INVALID")
    items: list[DecisionJournalItem] = []

    if watchlist is not None and source_filter in (None, "WATCHLIST_ATTENTION"):
        for entry in watchlist.entries(symbol=symbol, limit=min(HISTORY_LIMIT, limit)):
            events = (
                watchlist.attention_events(entry.episode_id, limit=10)
                if hasattr(watchlist, "attention_events")
                else [
                    {
                        "timestamp_utc": row.updated_utc,
                        "episode_id": row.episode_id,
                        "symbol": row.symbol,
                        "action": row.state,
                        "note": row.note,
                        "source_card_id": row.source_card_id,
                    }
                    for row in watchlist.history(entry.episode_id, limit=10)
                ]
            )
            for ev in events:
                items.append(DecisionJournalItem(
                    timestamp_ms=utc_milliseconds(ev["timestamp_utc"]),
                    episode_id=ev["episode_id"],
                    symbol=ev["symbol"],
                    action=ev["action"],
                    source="WATCHLIST_ATTENTION",
                    provenance_label=JOURNAL_SOURCES["WATCHLIST_ATTENTION"],
                    note=ev.get("note", ""),
                    ref_id=ev.get("source_card_id"),
                ))

    if manual_journal is not None and source_filter in (None, "MANUAL_JOURNAL"):
        for row in manual_journal.list_events(missing_ok=True):
            if symbol is not None and row["symbol"] != symbol:
                continue
            items.append(DecisionJournalItem(
                timestamp_ms=row["reported_venue_ms"],
                episode_id=row.get("linked_episode_id"),
                symbol=row["symbol"],
                action=row["event_kind"],
                source="MANUAL_JOURNAL",
                provenance_label=JOURNAL_SOURCES["MANUAL_JOURNAL"],
                note=row.get("note", ""),
                ref_id=row.get("trade_id"),
            ))

    if source_filter in (None, "VERIFIED_AI_ADVISORY"):
        for adv in verified_advisories:
            if getattr(adv, "verification_status", None) != "VERIFIED":
                continue
            if symbol is not None and adv.symbol != symbol:
                continue
            items.append(DecisionJournalItem(
                timestamp_ms=utc_milliseconds(adv.generated_utc),
                episode_id=None,
                symbol=adv.symbol,
                action="VERIFIED_AI",
                source="VERIFIED_AI_ADVISORY",
                provenance_label=JOURNAL_SOURCES["VERIFIED_AI_ADVISORY"],
                note=f"{adv.routing_tier} · {adv.model_executed or adv.model_requested}",
                ref_id=adv.advisory_id,
            ))

    if source_filter in (None, "EXCHANGE_OBSERVATION"):
        for obs in exchange_observations:
            obs_sym = obs.get("symbol") if isinstance(obs, dict) else getattr(obs, "symbol", None)
            if not obs_sym or (symbol is not None and obs_sym != symbol):
                continue
            ts = obs.get("timestamp_ms") if isinstance(obs, dict) else getattr(obs, "timestamp_ms", None)
            if type(ts) is not int or ts <= 0:
                continue
            items.append(DecisionJournalItem(
                timestamp_ms=ts,
                episode_id=obs.get("episode_id") if isinstance(obs, dict) else getattr(obs, "episode_id", None),
                symbol=obs_sym,
                action="EXCHANGE_FILL",
                source="EXCHANGE_OBSERVATION",
                provenance_label=JOURNAL_SOURCES["EXCHANGE_OBSERVATION"],
                note="",
                ref_id=obs.get("ref_id") if isinstance(obs, dict) else getattr(obs, "ref_id", None),
            ))

    if source_filter in (None, "PROSPECTIVE_SCORECARD"):
        for obs in scorecard_observations:
            obs_sym = obs.get("symbol") if isinstance(obs, dict) else getattr(obs, "symbol", None)
            if not obs_sym or (symbol is not None and obs_sym != symbol):
                continue
            ts = obs.get("timestamp_ms") if isinstance(obs, dict) else getattr(obs, "timestamp_ms", None)
            if type(ts) is not int or ts <= 0:
                continue
            items.append(DecisionJournalItem(
                timestamp_ms=ts,
                episode_id=obs.get("episode_id") if isinstance(obs, dict) else getattr(obs, "episode_id", None),
                symbol=obs_sym,
                action="SCORECARD_OBSERVATION",
                source="PROSPECTIVE_SCORECARD",
                provenance_label=JOURNAL_SOURCES["PROSPECTIVE_SCORECARD"],
                note="",
                ref_id=obs.get("sample_id") if isinstance(obs, dict) else getattr(obs, "sample_id", None),
            ))

    items.sort(key=lambda row: (-row.timestamp_ms, row.source, row.symbol, row.ref_id or ""))
    return tuple(items[:limit])


def render_decision_journal(
    items: tuple[DecisionJournalItem, ...],
    *,
    symbols,
    symbol=None,
    source_filter=None,
    page=0,
    action=None,
    notice=None,
    simulation=False,
) -> dict:
    """Render compact native Feishu Decision Journal card with strict provenance separation."""
    counts = Counter(item.source for item in items)
    pages = max(1, (len(items) + JOURNAL_PAGE_SIZE - 1) // JOURNAL_PAGE_SIZE)
    page = min(page, pages - 1)
    show = items[page * JOURNAL_PAGE_SIZE:(page + 1) * JOURNAL_PAGE_SIZE]
    sources = (
        ("人工意向", "WATCHLIST_ATTENTION", "warn", "track"),
        ("手工日志", "MANUAL_JOURNAL", "primary", "audit"),
        ("交易所观测", "EXCHANGE_OBSERVATION", "gain", "activity"),
        ("前瞻评分卡", "PROSPECTIVE_SCORECARD", "secondary", "market"),
        ("已核验 AI", "VERIFIED_AI_ADVISORY", "ai", "ai"),
    )
    source_tiles = [
        v6.compact_metric(label, counts[key], role if counts[key] else "secondary", tinted=False)
        for label, key, role, _ in sources
    ]
    body = [
        v6.section("决策来源", "audit"),
        v6.metrics(*source_tiles[:3]),
        v6.metrics(*source_tiles[3:]),
        v6.caption("口径隔离：人工意向、手工日志、交易所观测、假设评分卡与 AI 研判分源展示，不推断成交或实盘盈亏。"),
    ]
    if notice:
        body.append(ui.callout(_t(notice), "warn"))
    if action:
        body.append(_actions(
            _select([("ALL", "全部币种"), *((s, s) for s in symbols)], symbol or "ALL",
                    action("filter"), disabled=simulation),
            _select([("ALL", "全部来源"), *((k, k) for k in JOURNAL_SOURCES)], source_filter or "ALL",
                    action("filter_source"), disabled=simulation),
        ))
    if show:
        for item in show:
            act_zh = JOURNAL_ACTION_LABELS.get(item.action, item.action)
            head = f"**{_t(item.symbol)}** · {_t(act_zh)} · {_time(item.timestamp_ms)}"
            meta = " · ".join(filter(None, (
                item.source,
                f"事件 {_fingerprint(item.episode_id)}" if item.episode_id else None,
                f"编号 {_fingerprint(item.ref_id)}" if item.ref_id else None,
            )))
            line = f"{head}{HARD_BREAK}{ui.colored(meta, 'secondary')}"
            if item.note:
                line += f"{HARD_BREAK}{_t(item.note[:120])}"
            body.append(v6.timeline_item(
                JOURNAL_SOURCES.get(item.source, item.source),
                f"{_t(item.symbol)} · {_t(act_zh)} · {_time(item.timestamp_ms)}",
                " · ".join(filter(None, (meta, _t(item.note[:120]) if item.note else None))),
                role={"EXCHANGE_OBSERVATION": "gain", "VERIFIED_AI_ADVISORY": "ai",
                      "WATCHLIST_ATTENTION": "warn", "PROSPECTIVE_SCORECARD": "secondary"}.get(item.source, "primary"),
                icon={"EXCHANGE_OBSERVATION": "activity", "VERIFIED_AI_ADVISORY": "ai",
                      "WATCHLIST_ATTENTION": "track", "PROSPECTIVE_SCORECARD": "market"}.get(item.source, "audit"),
            ))
    else:
        body.append(ui.caption("当前筛选范围无决策日志记录"))
    if action:
        nav = []
        if page:
            nav.append(_button("上一页", action("page", page=page - 1), disabled=simulation))
        if page + 1 < pages:
            nav.append(_button("下一页", action("page", page=page + 1), disabled=simulation))
        if nav:
            body.append(_actions(*nav))
        body.append(_actions(
            _button("机会中心", action("center"), disabled=simulation),
            _button("市场全景", action("overview"), disabled=simulation),
        ))
    title = v6.header(
        "QUANT · 决策日志",
        subtitle=SIMULATION if simulation else f"第 {page + 1}/{pages} 页 · 分源溯源（只读）",
        icon="audit", status=("warn", "模拟验收") if simulation else None,
        template="blue",
    )
    return _bounded_card(title, body)
