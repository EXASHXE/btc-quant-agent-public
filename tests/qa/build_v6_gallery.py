"""Build a deterministic, offline-only V6 card gallery for browser QA.

All cards are synthetic and explicitly NON-SENDABLE. No network, credentials,
live market data, account APIs, or trade actions are used.
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for source in sorted((ROOT / "packages").glob("*/src")):
    sys.path.insert(0, str(source))
sys.path.insert(0, str(ROOT / "tests" / "phase02"))
sys.path.insert(0, str(ROOT / "tests" / "phase01"))

from test_v15_client05_premium import _illustration
from test_v15_client05_sol import OVERVIEW, _bind, _overview, _overview_cards, _text
from test_v15_v6_integrated_terminal import NOW, _fresh_account, _pos, _qualified_candidate

from quant_agent_bridge.client05_cards import render_inspection, render_opportunity, render_overview
from quant_agent_bridge.client05_interaction import overview_binding
from quant_agent_bridge.feishu_payload import native_payload_within_limits, tagged_objects
from quant_agent_bridge.guardian_incidents import (
    GuardianIncidentLedger,
    sanitized_account_scope_digest,
)
from quant_agent_bridge.mtf_regime_view import build_mtf_regime_view, render_mtf_regime_card
from quant_agent_bridge.opportunity_center import (
    DecisionJournalItem,
    OpportunityEntry,
    render_center,
    render_decision_journal,
)
from quant_agent_bridge.risk_center import (
    build_risk_center_view,
    render_incident_detail,
    render_risk_center,
)
from quant_agent_bridge.unified_opportunity_view import build_unified_opportunity_view
from quant_core.account_context import OpenOrdersSnapshotV1
from quant_core.monitoring_contracts import utc_timestamp
from quant_core.portfolio_risk import OwnerRiskPolicy
from quant_core.position_guardian import PositionGuardian


def _card_sets() -> dict[str, dict]:
    base_cards = _overview_cards()
    summary = _overview(base_cards)
    cards: dict[str, dict] = {}

    cards["market_overview"] = render_overview(
        summary, selected="BTCUSDT",
        action=_bind("overview", overview_binding(summary), "BTCUSDT"),
    )

    expanded = (*summary.configured_symbols, "ADAUSDT", "DOGEUSDT", "XRPUSDT", "LTCUSDT",
                "TRXUSDT", "BNBUSDT", "AVAXUSDT", "ATOMUSDT", "SUIUSDT", "OPUSDT")
    import quant_agent_bridge.market_summary_view as summary_module
    original_symbols = summary_module.SUPPORTED_SUMMARY_SYMBOLS
    try:
        summary_module.SUPPORTED_SUMMARY_SYMBOLS = expanded
        from quant_agent_bridge.market_summary_view import build_market_summary_view
        expanded_view = build_market_summary_view(
            configured_symbols=expanded, tick_ms=OVERVIEW, now_ms=OVERVIEW,
            cards=list(base_cards.values()), allow_synthetic=True,
        )
    finally:
        summary_module.SUPPORTED_SUMMARY_SYMBOLS = original_symbols
    cards["overview_15"] = render_overview(
        expanded_view, selected="BTCUSDT",
        action=_bind("overview", overview_binding(expanded_view), "BTCUSDT"),
    )

    long_card = _illustration("LONG")
    long_card["historical_demo"] = True
    long_view = build_unified_opportunity_view(long_card, now_ms=OVERVIEW)
    cards["long_opportunity"] = render_opportunity(
        long_view, long_card,
        action=_bind("candidate", long_card["card_id"], long_card["symbol"]),
        ai_state="UNAVAILABLE", workspace=False,
    )

    short_card = _illustration("SHORT")
    short_card["historical_demo"] = True
    short_view = build_unified_opportunity_view(short_card, now_ms=OVERVIEW)
    cards["short_opportunity"] = render_opportunity(
        short_view, short_card,
        action=_bind("candidate", short_card["card_id"], short_card["symbol"]),
        ai_state="UNAVAILABLE", workspace=False,
    )

    inspection_card = base_cards["BTCUSDT"]
    inspection_view = build_unified_opportunity_view(inspection_card, now_ms=OVERVIEW)
    btc_row = next(row for row in summary.rows if row.symbol == "BTCUSDT")
    cards["single_coin_inspection"] = render_inspection(
        inspection_view, inspection_card, summary_row=btc_row,
        action=_bind("inspection", inspection_card["card_id"], inspection_card["symbol"]),
        ai_state="UNAVAILABLE",
    )

    center_entry = OpportunityEntry(
        long_card.get("episode_id") or long_card["card_id"], long_card,
        "OBSERVING", None, OVERVIEW, "UNTRACKED",
    )
    cards["v6_center"] = render_center(
        (center_entry,), symbols=summary.configured_symbols,
        simulation=True, v6_nav=True,
    )
    journal_items = (
        DecisionJournalItem(OVERVIEW, center_entry.episode_id, "BTCUSDT", "WATCH",
                            "WATCHLIST_ATTENTION", "模拟人工关注", "仅用于卡片视觉验收"),
        DecisionJournalItem(OVERVIEW - 60_000, center_entry.episode_id, "ETHUSDT", "TRADE_NOTE",
                            "MANUAL_JOURNAL", "模拟手工日志", "不代表真实成交或盈亏"),
        DecisionJournalItem(OVERVIEW - 120_000, center_entry.episode_id, "SOLUSDT", "EXCHANGE_FILL",
                            "EXCHANGE_OBSERVATION", "模拟交易所观测", "只读演示"),
    )
    cards["decision_journal"] = render_decision_journal(
        journal_items, symbols=summary.configured_symbols, simulation=True,
    )

    with tempfile.TemporaryDirectory(prefix="quant-v6-visual-guardian-") as temp_dir:
        # Account unavailable must never be rendered as a confirmed flat account.
        guardian_unavailable = PositionGuardian(universe_symbols=summary.configured_symbols)
        unavailable_report = guardian_unavailable.evaluate(
            now_ms=NOW, account=None, positions=(), open_orders=None,
        )
        unavailable_state = Path(temp_dir) / "unavailable"
        unavailable_state.mkdir(mode=0o700)
        unavailable_ledger = GuardianIncidentLedger(unavailable_state)
        unavailable_transitions = unavailable_ledger.ingest_report(
            unavailable_report,
            account_scope_digest=sanitized_account_scope_digest("v6_visual_unavailable"),
            now_ms=NOW,
        )
        unavailable_incidents = tuple(item.incident for item in unavailable_transitions)
        unavailable_view = build_risk_center_view(
            now_ms=NOW, account=None, positions=(), open_orders=None,
            guardian_report=unavailable_report, incidents=unavailable_incidents,
            owner_policy=OwnerRiskPolicy(), universe_symbols=summary.configured_symbols,
        )
        cards["risk_center_unavailable"] = render_risk_center(unavailable_view, simulation=True)

        # Partial order visibility with one synthetic position and an explicit observation gap.
        account = _fresh_account(NOW, open_positions=1)
        positions = (_pos("BTCUSDT", side="BOTH", qty="0.1", mark="50000", liq="45000"),)
        unavailable_orders = OpenOrdersSnapshotV1(
            utc_timestamp(NOW), "UNAVAILABLE", "UNAVAILABLE", (),
        )
        guardian_partial = PositionGuardian(universe_symbols=summary.configured_symbols)
        partial_report = guardian_partial.evaluate(
            now_ms=NOW, account=account, positions=positions, open_orders=unavailable_orders,
        )
        partial_state = Path(temp_dir) / "partial"
        partial_state.mkdir(mode=0o700)
        partial_ledger = GuardianIncidentLedger(partial_state)
        partial_transitions = partial_ledger.ingest_report(
            partial_report,
            account_scope_digest=sanitized_account_scope_digest("v6_visual_partial"),
            now_ms=NOW,
        )
        partial_incidents = tuple(item.incident for item in partial_transitions)
        partial_view = build_risk_center_view(
            now_ms=NOW, account=account, positions=positions, open_orders=unavailable_orders,
            guardian_report=partial_report, incidents=partial_incidents,
            owner_policy=OwnerRiskPolicy(), universe_symbols=summary.configured_symbols,
        )
        cards["risk_center_partial"] = render_risk_center(partial_view, simulation=True)

        # A separate synthetic critical Guardian event is displayed without private IDs.
        empty_orders = OpenOrdersSnapshotV1(utc_timestamp(NOW), "OK", "OK", ())
        guardian_critical = PositionGuardian(universe_symbols=summary.configured_symbols)
        critical_report = guardian_critical.evaluate(
            now_ms=NOW, account=account, positions=positions, open_orders=empty_orders,
        )
        critical_state = Path(temp_dir) / "critical"
        critical_state.mkdir(mode=0o700)
        critical_ledger = GuardianIncidentLedger(critical_state)
        critical_transitions = critical_ledger.ingest_report(
            critical_report,
            account_scope_digest=sanitized_account_scope_digest("v6_visual_critical"),
            now_ms=NOW,
        )
        critical = next((item for item in critical_transitions if item.should_notify), None)
        if critical is not None:
            cards["guardian_incident_detail"] = render_incident_detail(
                critical.incident,
                notifications=critical_ledger.incident_notifications(critical.incident.incident_id),
                simulation=True,
            )

    mtf_card, mtf_context = _qualified_candidate()
    mtf_card["historical_demo"] = True
    mtf_view = build_mtf_regime_view(mtf_card, market_context=mtf_context, now_ms=NOW)
    cards["mtf_regime_full"] = render_mtf_regime_card(mtf_view, simulation=True)

    for name, card in cards.items():
        if not native_payload_within_limits(card):
            raise RuntimeError(f"V6_GALLERY_CARD_LIMIT:{name}:{tagged_objects(card)}")
        if card.get("schema") != "2.0":
            raise RuntimeError(f"V6_GALLERY_CARD_SCHEMA:{name}")
        if "模拟行情" not in _text(card):
            raise RuntimeError(f"V6_GALLERY_SIMULATION_LABEL_MISSING:{name}")
    return cards


GALLERY_TEMPLATE = r'''<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>QUANT V6 · Offline Visual QA</title>
<style>
:root { color-scheme: light; --page:#f2f5f9; --surface:#fff; --text:#182335; --muted:#66758a; --line:#dfe6ef; --shadow:0 8px 28px rgba(26,42,68,.09); --accent:#2563eb; --button:#eef2f7; }
:root[data-theme="dark"] { color-scheme:dark; --page:#0a1220; --surface:#111d2d; --text:#e8eef8; --muted:#9aabc0; --line:#27374c; --shadow:0 10px 30px rgba(0,0,0,.28); --accent:#70a8ff; --button:#1b2b40; }
* { box-sizing:border-box; }
html,body { margin:0; width:100%; min-height:100%; overflow-x:hidden; background:var(--page); color:var(--text); font-family:Inter,"Segoe UI",system-ui,sans-serif; }
body { padding:12px 0 28px; }
.page-title { width:min(calc(100% - 24px),680px); margin:0 auto 12px; color:var(--muted); font-size:12px; letter-spacing:.08em; }
.sample { width:100%; display:flex; flex-direction:column; align-items:center; gap:14px; }
.native-card { width:min(calc(100% - 24px),680px); min-width:0; background:var(--surface); color:var(--text); border:1px solid var(--line); border-radius:16px; box-shadow:var(--shadow); overflow:hidden; }
.card-header { padding:14px 16px; border-bottom:1px solid var(--line); background:linear-gradient(120deg,rgba(37,99,235,.07),transparent 65%); }
.header-top { display:flex; align-items:center; gap:9px; min-width:0; }
.header-icon { width:28px; height:28px; border-radius:9px; display:grid; place-items:center; background:var(--button); color:var(--accent); flex:0 0 auto; font-size:16px; }
.title-label { min-width:0; font-size:16px; font-weight:750; line-height:1.3; overflow-wrap:anywhere; }
.subtitle { margin:6px 0 0 37px; color:var(--muted); font-size:11px; line-height:1.45; overflow-wrap:anywhere; }
.badges { display:flex; flex-wrap:wrap; gap:5px; margin:8px 0 0 37px; }
.badge { display:inline-flex; align-items:center; padding:3px 7px; border-radius:999px; background:var(--button); color:var(--muted); font-size:10px; line-height:1.3; }
.card-body { display:flex; flex-direction:column; gap:9px; padding:12px 14px; min-width:0; }
.markdown,.col,.title-label,.plain,.div-text { min-width:0; max-width:100%; overflow-wrap:anywhere; word-break:normal; white-space:normal; }
.markdown { font-size:12px; line-height:1.5; color:var(--text); }
.markdown strong { font-weight:750; }
.section-label { display:flex; align-items:center; gap:7px; padding-top:2px; font-size:12px; font-weight:750; color:var(--text); }
.section-icon { display:inline-grid; place-items:center; width:19px; height:19px; border-radius:6px; background:var(--button); color:var(--accent); font-size:11px; flex:0 0 auto; }
.column-set { display:flex; align-items:stretch; gap:5px; min-width:0; width:100%; }
.col { flex:1 1 0; min-width:0; border-radius:9px; padding:7px 8px; font-size:11px; line-height:1.45; }
.div-text { font-size:11px; line-height:1.45; }
.muted { color:var(--muted); }
hr { width:100%; border:0; border-top:1px solid var(--line); margin:1px 0; }
details { min-width:0; border:1px solid var(--line); border-radius:10px; overflow:hidden; }
details > summary { cursor:pointer; padding:9px 10px; font-size:12px; font-weight:700; list-style:none; overflow-wrap:anywhere; }
details > summary::-webkit-details-marker { display:none; }
details > summary::after { content:"＋"; float:right; color:var(--muted); }
details[open] > summary::after { content:"−"; }
.details-body { padding:8px 10px 10px; border-top:1px solid var(--line); display:flex; flex-direction:column; gap:7px; min-width:0; }
button,select { max-width:100%; min-width:0; border:1px solid var(--line); border-radius:8px; padding:7px 9px; background:var(--button); color:var(--muted); font-size:11px; }
button:disabled,select:disabled { opacity:.75; cursor:not-allowed; }
.chart { width:100%; min-width:0; border:1px solid var(--line); border-radius:10px; padding:7px; background:var(--page); overflow:hidden; }
.chart svg { display:block; width:100%; height:116px; }
.chart-label { color:var(--muted); font-size:10px; margin-bottom:3px; }
.plain { font-size:11px; line-height:1.45; }
@media (max-width:360px) { .card-body { padding:10px 9px; gap:8px; } .col { padding:6px 5px; font-size:10px; } .title-label { font-size:15px; } .markdown { font-size:11px; } }
</style>
</head>
<body>
<div class="page-title">QUANT V6 · OFFLINE / SYNTHETIC / NON-SENDABLE</div>
<div id="app" class="sample"></div>
<script>
const CARDS = __CARDS__;
const params = new URLSearchParams(location.search);
const selected = params.get("case");
const theme = params.get("theme") || "light";
document.documentElement.dataset.theme = theme;
const iconMap = {
 "insert-chart":"▥","arrow-up":"▲","arrow-down":"▼","safe-pass":"⬡","target":"◎",
 "okr":"◎","proportion":"◫","outline":"◈","list-check":"≡","robot":"✦",
 "card-search":"⌕","preview":"◉","signal":"⌁","collection":"▦",
 "history":"◷","shield":"⬡","refresh":"↻","search":"⌕","info":"i",
 "warning":"!","audit":"≡","activity":"⌁","default":"◆"
};
function iconText(icon) {
 const token = icon && (icon.token || icon.name) || "";
 for (const key of Object.keys(iconMap)) if (key !== "default" && token.includes(key)) return iconMap[key];
 return iconMap.default;
}
function esc(v) {
 return String(v === undefined || v === null ? "" : v).replace(/[&<>"]/g,function(ch) {
  return {"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[ch];
 });
}
function markdown(v,card) {
 let s = String(v || "").replace(/\*\*(.+?)\*\*/gs,"<strong>$1</strong>").replace(/\n/g,"<br>");
 s = s.replace(/<font color=['"](cus-[0-9]+)['"]>(.*?)<\/font>/gs,function(_,token,inner) {
  return '<span style="color:' + styleColor(card,token) + '">' + inner + '</span>';
 });
 return s;
}
function styleColor(card,token) {
 const colors = (((card || {}).config || {}).style || {}).color || {};
 const value = colors[token];
 if (typeof value === "string") return value;
 if (value && typeof value === "object") return value[theme + "_mode"] || value[theme] || value.light_mode || value.dark_mode || "transparent";
 return "transparent";
}
function chartNode(el) {
 const spec = el.chart_spec || {};
 const rows = ((spec.data || {}).values || []);
 const isBar = spec.type === "bar" || spec.direction === "horizontal";
 const valueField = isBar ? (spec.xField || "value") : (spec.yField || "close");
 const values = rows.map(function(row){return Number(row[valueField]);}).filter(Number.isFinite);
 if (!values.length) return '<div class="chart"><div class="chart-label">价格结构图</div><div class="muted">暂无可绘制数据</div></div>';
 const lo = Math.min.apply(null,values), hi = Math.max.apply(null,values), span = Math.max(1e-9,hi-lo);
 const pts = values.map(function(v,i){return (12+i*(376/Math.max(1,values.length-1)))+","+(100-((v-lo)/span)*78);}).join(" ");
 let bars = "";
 if (isBar) {
  const min = Math.min(0,lo), max = Math.max(0,hi), range = Math.max(1e-9,max-min);
  const zeroX = 12 + ((0-min)/range)*376;
  const height = Math.max(10,96/values.length);
  bars = rows.map(function(row,i) {
   const v = Number(row[valueField]);
   if (!Number.isFinite(v)) return "";
   const x = 12 + ((Math.min(0,v)-min)/range)*376;
   const end = 12 + ((Math.max(0,v)-min)/range)*376;
   const role = row.role || "neutral";
   const color = role === "risk" ? "#CB4B58" : role === "reward" ? "#258553" : role === "mark" ? "#477EC4" : "#778392";
   const y = 8 + i*height;
   return '<rect x="'+x+'" y="'+y+'" width="'+Math.max(1,end-x)+'" height="'+Math.max(5,height-3)+'" rx="3" fill="'+color+'"/>';
  }).join("") + '<line x1="'+zeroX+'" y1="4" x2="'+zeroX+'" y2="112" stroke="var(--muted)" stroke-dasharray="3 3"/>';
 } else {
  bars = '<polyline points="'+pts+'" fill="none" stroke="var(--accent)" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/>';
 }
 return '<div class="chart"><div class="chart-label">'+esc(spec.title || "价格结构 / 计划价位")+'</div><svg viewBox="0 0 400 116" preserveAspectRatio="none">'+bars+'</svg></div>';
}
function render(el,card) {
 if (!el || typeof el !== "object") return "";
 const tag = el.tag;
 if (tag === "markdown") return '<div class="markdown">'+markdown(el.content,card)+'</div>';
 if (tag === "div") {
  const t = el.text || {}, txt = t.content || "";
  const ic = el.icon ? '<span class="section-icon">'+iconText(el.icon)+'</span>' : "";
  return '<div class="div-text">'+ic+'<span>'+(t.tag === "lark_md"?markdown(txt,card):esc(txt).replace(/\n/g,"<br>"))+'</span></div>';
 }
 if (tag === "plain_text") return '<span class="plain">'+esc(el.content)+'</span>';
 if (tag === "column_set") return '<div class="column-set">'+(el.columns||[]).map(function(x){return render(x,card);}).join("")+'</div>';
 if (tag === "column") {
  const bg = styleColor(card,el.background_style), fg = styleColor(card,el.text_color);
  return '<div class="col" style="background:'+bg+';'+(fg&&fg!=="transparent"?'color:'+fg+';':'')+'flex:'+Math.max(1,Number(el.weight)||1)+'">'+(el.elements||[]).map(function(x){return render(x,card);}).join("")+'</div>';
 }
 if (tag === "collapsible_panel") return '<details><summary>'+esc(el.title||el.element_id||"展开详情")+'</summary><div class="details-body">'+(el.elements||[]).map(function(x){return render(x,card);}).join("")+'</div></details>';
 if (tag === "button") return '<button disabled>'+esc(((el.text||{}).content)||"操作")+'</button>';
 if (tag === "select_static") {
  const opts = el.options || [];
  return '<select disabled><option>'+esc(el.placeholder||"请选择")+'</option>'+opts.map(function(o){return '<option>'+esc(o.text||o.value||o)+'</option>';}).join("")+'</select>';
 }
 if (tag === "chart") return chartNode(el);
 if (tag === "text_tag") return '<span class="badge">'+esc(((el.text||{}).content)||el.text||"状态")+'</span>';
 if (tag === "hr") return "<hr>";
 return "";
}
function cardNode(name,card) {
 const h = card.header || {};
 const title = (h.title||{}).content || h.title || name;
 const subtitle = (h.subtitle||{}).content || h.subtitle || "";
 const badges = (h.text_tag_list||[]).map(function(t){return '<span class="badge">'+esc(((t.text||{}).content)||"")+'</span>';}).join("");
 const icon = h.icon ? iconText(h.icon) : "◆";
 const body = ((card.body||{}).elements||[]).map(function(el){return render(el,card);}).join("");
 return '<article class="native-card"><header class="card-header"><div class="header-top"><span class="header-icon">'+icon+'</span><div class="title-label">'+esc(title)+'</div></div><div class="subtitle">'+esc(subtitle)+'</div><div class="badges">'+badges+'</div></header><section class="card-body">'+body+'</section></article>';
}
const root = document.getElementById("app");
if (selected && CARDS[selected]) {
 root.innerHTML = cardNode(selected,CARDS[selected]);
} else {
 root.innerHTML = ["long_opportunity","short_opportunity"].map(function(k){return cardNode(k,CARDS[k]);}).join("");
}
</script>
</body>
</html>
'''


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out-dir", type=Path, required=True)
    args = parser.parse_args()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    cards = _card_sets()
    payload = {
        "artifact": "QUANT_V6_OFFLINE_VISUAL_GALLERY",
        "non_sendable": True,
        "synthetic_only": True,
        "trade_mode": "DISABLED",
        "cards": cards,
    }
    (args.out_dir / "SIMULATED_NON_SENDABLE.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    )
    encoded = json.dumps(cards, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    (args.out_dir / "gallery.html").write_text(GALLERY_TEMPLATE.replace("__CARDS__", encoded))
    print(json.dumps({
        "status": "BUILT",
        "non_sendable": True,
        "cases": list(cards),
        "tagged_objects": {key: tagged_objects(value) for key, value in cards.items()},
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
