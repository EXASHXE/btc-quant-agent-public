"""Bounded owner review projection over published opportunities and the watchlist."""

from collections import Counter
from dataclasses import dataclass

from quant_core.model import digest
from quant_core.monitoring_contracts import utc_milliseconds

from . import native_card_ui as ui
from .client05_cards import (
    HARD_BREAK,
    SIMULATION,
    _actions,
    _bounded_card,
    _button,
    _select,
    _t,
    _time,
)
from .facade import BridgeError, card_evidence
from .market_summary_view import translate_summary_reason

PAGE_SIZE = 5
HISTORY_LIMIT = 50
LABELS = {
    "DISCOVERED": ("secondary", "已发现"), "OBSERVING": ("warn", "观察"),
    "CONFIRMED": ("gain", "行情确认"), "INVALID": ("stop", "失效"),
    "EXPIRED": ("warn", "到期"), "CLOSED": ("secondary", "已归档"),
}
ATTENTION = {"WATCH": "已关注", "SKIP": "已跳过", "INTENDED_ACTION": "已记人工意向"}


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


def project_center(facade, watchlist, symbols, now_ms, *, symbol=None, delivered_status=None):
    """Current published episodes plus up to 50 historical attention records."""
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
        entries.append(OpportunityEntry(
            episode_id, card, market_state, row.state if row else None,
            max(card["evaluated_ms"], utc_milliseconds(row.updated_utc) if row else 0),
        ))
    return tuple(sorted(entries, key=lambda entry: (-entry.updated_ms, entry.episode_id)))


def center_binding(entries, symbol):
    return digest(["CLIENT07_OPPORTUNITY_CENTER", symbol, [
        (entry.episode_id, entry.card["card_id"], entry.lifecycle, entry.attention, entry.updated_ms)
        for entry in entries
    ]])


def opportunity_detail(facade, watchlist, entry, now_ms, *, manual_advisories):
    history = facade.episode_history(entry.episode_id, limit=6)
    cards = [card for card in history if card_evidence(card) == "GENUINE" and not card.get("historical_demo")]
    if not cards or cards[-1]["card_id"] != entry.card["card_id"]:
        cards = sorted({card["card_id"]: card for card in (*cards, entry.card)}.values(),
                       key=lambda card: (card["evaluated_ms"], card["card_id"]))[-6:]
    timeline = [(card["evaluated_ms"], LABELS[lifecycle(card, card["evaluated_ms"])][1]) for card in cards]
    for attention in watchlist.history(entry.episode_id, limit=3):
        timeline.append((utc_milliseconds(attention.updated_utc), ATTENTION[attention.state]))
    bound = {card["card_id"]: card for card in cards}
    advisories = list(manual_advisories(bound.keys()))
    for card in cards:
        _, advisory, public = watchlist.details(card)
        if public and advisory is not None:
            advisories.append(advisory)
    verified = []
    for advisory in advisories:
        card = bound[advisory.source_card_id]
        if (advisory.verification_status == "VERIFIED" and advisory.core_market_status == card["market_status"]
                and advisory.source_publication_sha256 == (card.get("evaluation_receipt") or {}).get(
                    "source_publication_sha256")
                and card["evaluated_ms"] <= utc_milliseconds(advisory.generated_utc) <= now_ms):
            verified.append(advisory)
    last = max(verified, key=lambda advisory: utc_milliseconds(advisory.generated_utc), default=None)
    return tuple(sorted(set(timeline), reverse=True)[:6]), last


def _entry_caption(entry):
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
    meta = " · ".join(filter(None, (_t(strategy) if strategy else None, _t(horizon) if horizon else None,
                                    ATTENTION.get(entry.attention), _time(entry.updated_ms))))
    return ui.caption(f"**{name}**{HARD_BREAK}{meta}")


def render_center(entries, *, symbols, symbol=None, page=0, detail=None, timeline=(), advisory=None,
                  action=None, notice=None, simulation=False):
    count = Counter(entry.lifecycle for entry in entries)
    pages = max(1, (len(entries) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, pages - 1)
    show = entries[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    body = [ui.caption(" · ".join(f"{label} {count[key]}" for key, (_, label) in LABELS.items()))]
    if notice:
        body.append(ui.caption(_t(notice)))
    if action:
        body.append(_select([("ALL", "全部"), *((item, item) for item in symbols)], symbol or "ALL",
                            action("filter"), disabled=simulation))
    if detail:
        body.append(_entry_caption(detail))
        reasons = detail.card.get("reasons") or []
        if reasons:
            body.append(ui.caption("**资格与风险** · " + _t(translate_summary_reason(reasons[0]))))
        if advisory:
            body.append(ui.caption("**最近已核验研判** · " + _time(utc_milliseconds(advisory.generated_utc))
                                   + HARD_BREAK + _t(advisory.grounded_thesis)))
        if timeline:
            body.append(ui.panel("事件时间线", "episode_timeline", ui.caption(HARD_BREAK.join(
                f"{_time(stamp)} · {label}" for stamp, label in timeline)), icon="audit"))
    elif show:
        for entry in show:
            body.append(_entry_caption(entry))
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
    title = ui.header("机会中心", subtitle=SIMULATION if simulation else f"第 {page + 1}/{pages} 页 · 行情与人工关注",
                      icon=ui.semantic_icon("track"))
    return _bounded_card(title, body)
