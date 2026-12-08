"""V3 offline product fixtures and durable delivery tests. No real model or provider calls."""
import json
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_v13_market_summary import DAY_4H, CFG_SHA, _card
from test_v15_client05_sol import _bind, _buttons, _text, _qualified_candidate
from test_v15_client07_workspace import workspace  # noqa: F401
from test_w2_p0_daily_use_hardening import SENDER, SIGNING_KEY, interaction  # noqa: F401

from quant_agent_bridge import advisory_v3 as v3
from quant_agent_bridge.ai_workspace import ReviewBinding
from quant_agent_bridge.client05_interaction import CapturedMarket, Client05Interaction, overview_binding
from quant_agent_bridge.event_advisory import BackendReply, estimate_tokens
from quant_agent_bridge.event_llm_gate import EventAdvisoryPolicy
from quant_agent_bridge.hermes_adapter import HOME_CHAT, FeishuOrigin
from quant_agent_bridge.market_summary_view import build_market_summary_view
from quant_agent_bridge.outbox import SummaryDeliveryKey, SummaryDeliveryOutbox
from quant_transport.routes import DAILY_USE_SYMBOLS

SKILL = Path(__file__).resolve().parents[2] / "packages/quant_agent_bridge/hermes_assets/skills/quant-advisory"
NOW = DAY_4H + 16_000

def capture(*, status="NO_SETUP", divergence=False, missing=False):
    cards = {s: _card(s, DAY_4H, status=status if s == "BTCUSDT" else "NO_SETUP",
                      regime_state="DOWN" if divergence and s == "ETHUSDT" else "UP")
             for s in DAILY_USE_SYMBOLS if not missing or s != "LINKUSDT"}
    view = build_market_summary_view(configured_symbols=DAILY_USE_SYMBOLS, tick_ms=DAY_4H, now_ms=NOW,
                                     cards=list(cards.values()), latest_in_window=True)
    return CapturedMarket(view, cards, {})

def response(body, *, contrary=True):
    symbol = body["symbols"][0]
    e = body["evidence"]
    ref = symbol + ".structure"
    if e[ref][0] == "UNAVAILABLE":
        ref = symbol + ".state"
    return {"schema": v3.RESPONSE, **{k: body[k] for k in v3.BINDINGS},
            "thesis": {"text": "趋势与触发条件需分开观察", "refs": [ref]},
            "supporting_evidence": [{"text": "结构方向不等同于设置成立", "refs": [ref, symbol+".state"]}],
            "contradictory_evidence": [{"text": "尚缺触发确认", "refs": [symbol+".state"]}] if contrary else [],
            "conditional_scenarios": [{"text": "等待收盘结构进一步确认", "refs": [ref]}],
            "watch_conditions": [],
            "limitations": [{"text": "缺少真实订单流", "refs": [symbol+".true_orderflow"]}],
            "numeric_refs": []}

def backend(prompt, **kwargs):
    return BackendReply(json.dumps(response(json.loads(prompt)), ensure_ascii=False).encode(), kwargs["model_requested"])

@pytest.mark.parametrize("status,divergence,missing", [
    ("NO_SETUP",False,False),("WATCH",False,False),("EXECUTABLE",False,False),
    ("INVALID",False,False),("NO_SETUP",True,False),("NO_SETUP",False,True)])
def test_market_contract(status, divergence, missing):
    c = capture(status=status, divergence=divergence, missing=missing)
    b = v3.build_bundle(c, scope="MARKET", snapshot_id=overview_binding(c.view), tier="FAST")
    assert b.body["execution_eligible"] is False
    assert len(b.body["symbols"]) == 5
    assert all("account" not in key for key in b.body["evidence"])
    skill,_ = v3.load_skill(SKILL)
    assert estimate_tokens(b.prompt)+estimate_tokens(skill)+100 <= 4096
    got = v3.verify(backend(b.prompt,model_requested="fixture-v1"),b,model="fixture-v1",maximum=512,now_ms=NOW)
    assert got["core_status"] == b.body["core_status"]
    assert got["thesis"]["text"]

@pytest.mark.parametrize("mutate", [
    lambda r: r.update(core_status="EXECUTABLE"),
    lambda r: r.update(skill_version="wrong"),
    lambda r: r["thesis"].update(refs=["invented"]),
    lambda r: r["thesis"].update(text="价格将上涨20%"),
    lambda r: r["thesis"].update(refs=["BTCUSDT.true_orderflow"]),
    lambda r: r.update(numeric_refs=["BTCUSDT.true_orderflow"]),
    lambda r: r["thesis"].update(text="过"*101),
])
def test_hard_failures(mutate):
    c=capture()
    b=v3.build_bundle(c,scope="MARKET",snapshot_id=overview_binding(c.view),tier="FAST")
    r=response(b.body); mutate(r)
    with pytest.raises(ValueError):
        v3.verify(BackendReply(json.dumps(r,ensure_ascii=False).encode(),"fixture-v1"),b,
                  model="fixture-v1",maximum=512,now_ms=NOW)

def test_routing():
    for state in ("INVALID","SOURCE_BLOCKED"):
        assert v3.route(scope="CANDIDATE",status=state,explicit=True,deep=True)=="ZERO"
    assert v3.route(scope="INSPECTION",status="NO_SETUP")=="ZERO"
    assert v3.route(scope="INSPECTION",status="NO_SETUP",explicit=True)=="FAST"
    assert v3.route(scope="CANDIDATE",status="WATCH",material=True)=="FAST"
    assert v3.route(scope="CANDIDATE",status="WATCH",conflict=True,material=True)=="STRONG"
    assert v3.route(scope="MARKET",status="NO_SETUP",periodic=True)=="FAST"

@pytest.fixture
def summary_client(private_state, interaction):
    c = capture()
    calls=[]; patches=[]
    out=SummaryDeliveryOutbox(private_state)
    key=SummaryDeliveryKey(HOME_CHAT,DAY_4H,CFG_SHA,c.view.source_publication_sha256,
                           c.view.summary_id,c.view.universe_digest,"a"*64)
    out.claim(key); out.finish(key,"PROVIDER_ACK","om_v3_summary")
    interaction.facade=SimpleNamespace(state=private_state, latest_cards=lambda *args: list(c.cards.values()))
    cfg=private_state/"v3-feishu.json"
    raw=json.dumps({"app_id":"fixture-app","app_secret":"fixture-secret","receive_id":HOME_CHAT,
                    "receive_id_type":"chat_id","native_radar_cards":True,"enable_native_card_update":True}).encode()
    cfg.write_bytes(raw); cfg.chmod(0o600)
    mode=["ack"]
    def generate(prompt,**kw):
        calls.append(json.loads(prompt)["scope"])
        return backend(prompt,**kw)
    def patch(message,card,key,config):
        patches.append((message,card,key))
        if mode[0]=="ambiguous":
            raise TimeoutError
        return 200,{"code":0}
    def make():
        return Client05Interaction(interaction,clock_ms=lambda:NOW,
            policy=EventAdvisoryPolicy(enabled=True,advisory_version="v2",max_input_tokens=8192,max_output_tokens=1024),
            ledger=private_state/"v3-review.sqlite",authorized=lambda:True,capture=lambda:c,enable_workspace=True,
            enable_v6_terminal=True,v3_backend=generate,update_transport=patch,update_config_path=cfg,
            update_config_sha256=sha256(raw).hexdigest())
    return SimpleNamespace(make=make,c=c,calls=calls,patches=patches,mode=mode,
                           origin=FeishuOrigin(SENDER,HOME_CHAT,"om_v3_summary",NOW))

def test_market_patch_ack_and_duplicate(summary_client):
    f=summary_client; cl=f.make()
    action=_bind("overview",overview_binding(f.c.view),"BTCUSDT")("market_ai")
    key=ReviewBinding(f.origin,action,None,NOW+10000,contract_version=v3.REQUEST).request_id
    assert "toast" in cl.handle(f.origin,action,signing_key=SIGNING_KEY)
    assert "toast" in cl.handle(f.origin,action,signing_key=SIGNING_KEY)
    f.make().tick(signing_key=SIGNING_KEY)
    assert f.calls==["MARKET"]
    assert len(f.patches)==1
    assert cl.workspace.outcome(key)["delivery"]=="UPDATED"
    card=f.patches[0][1]
    assert "已完成 · 已核验" in _text(card)
    assert {x["revision"] for x in _buttons(card).values()}=={2}
    assert "toast" in cl.handle(f.origin,action,signing_key=SIGNING_KEY)
    f.make().tick(signing_key=SIGNING_KEY)
    assert len(f.patches)==1

def test_inspection_patch_after_navigation(summary_client):
    f=summary_client; cl=f.make()
    overview=_bind("overview",overview_binding(f.c.view),"BTCUSDT")("inspect")
    result=cl.handle(f.origin,overview,signing_key=SIGNING_KEY)["card"]["data"]
    action=_buttons(result)["inspection_ai"]
    assert action["revision"]==2
    assert "toast" in cl.handle(f.origin,action,signing_key=SIGNING_KEY)
    f.make().tick(signing_key=SIGNING_KEY)
    assert f.calls==["INSPECTION"]
    assert len(f.patches)==1
    assert "已完成 · 已核验" in _text(f.patches[0][1])
    assert {x["revision"] for x in _buttons(f.patches[0][1]).values()}=={3}

def test_navigation_invalidates_pending_market(summary_client):
    f=summary_client; cl=f.make(); bind=_bind("overview",overview_binding(f.c.view),"BTCUSDT")
    cl.handle(f.origin,bind("market_ai"),signing_key=SIGNING_KEY)
    cl.handle(f.origin,bind("inspect"),signing_key=SIGNING_KEY)
    f.make().tick(signing_key=SIGNING_KEY)
    assert f.calls==[] and f.patches==[]

def test_summary_ambiguous_recovery(summary_client):
    f=summary_client; f.mode[0]="ambiguous"; cl=f.make()
    action=_bind("overview",overview_binding(f.c.view),"BTCUSDT")("market_ai")
    key=ReviewBinding(f.origin,action,None,NOW+10000,contract_version=v3.REQUEST).request_id
    cl.handle(f.origin,action,signing_key=SIGNING_KEY)
    cl.tick(signing_key=SIGNING_KEY)
    assert cl.workspace.outcome(key)["delivery"]=="AMBIGUOUS"
    f.make().tick(signing_key=SIGNING_KEY)
    assert len(f.patches)==1
    assert "toast" in cl.handle(f.origin,action,signing_key=SIGNING_KEY)
    with pytest.raises(ValueError):
        cl.reconcile_summary_update(replace(f.patches[0][2],payload_digest="b"*64),independently_confirmed=True)
    cl.reconcile_summary_update(f.patches[0][2],independently_confirmed=True)
    assert cl.workspace.outcome(key)["delivery"]=="UPDATED"

def test_candidate_v3_native_card_delivery(workspace):
    f=workspace; patches=[]; calls=[]
    def patch(message,card,key,config):
        patches.append((message,card,key))
        return 200,{"code":0}
    def generate(prompt,**kw):
        calls.append(json.loads(prompt))
        return backend(prompt,**kw)
    def make():
        cl=f.make(transport=patch)
        card=f.card; symbol=card["symbol"]; receipt=card["evaluation_receipt"]
        context=cl.interaction.market_context(card_id=card["card_id"])
        tick=receipt["bar_cutoff_venue_ms"]//14_400_000*14_400_000
        view=build_market_summary_view(configured_symbols=DAILY_USE_SYMBOLS,tick_ms=tick,now_ms=f.now[0],
             cards=[card],contexts_by_symbol={symbol:context},latest_in_window=True)
        cl.capture=lambda:CapturedMarket(view,{symbol:card},{symbol:context})
        cl.v3_backend=generate
        return cl
    cl=make()
    cl.handle(f.origin,f.value,signing_key=SIGNING_KEY)
    make().tick(signing_key=SIGNING_KEY)
    assert len(calls)==1 and calls[0]["scope"]=="CANDIDATE"
    assert calls[0]["core_status"]=="EXECUTABLE" and calls[0]["execution_eligible"] is False
    assert len(patches)==1 and patches[0][0]==f.origin.message_id
    assert "已完成 · 已核验" in _text(patches[0][1])
    assert f.calls==[]

def test_native_runs_skill_injection_and_zero_block(monkeypatch):
    from quant_agent_bridge import hermes_runs_client as native
    observed=[]
    monkeypatch.setattr(native,"HermesRunsClient",lambda *a,**kw: object())
    def run(client,request,**kwargs):
        observed.append((request,kwargs))
        return BackendReply(b"{}",kwargs["model_requested"])
    monkeypatch.setattr(native,"run_advisory_request",run)
    invoke=native.hermes_v3_backend(Path("/unused"),"fixture-provider",skill_directory=SKILL)
    c=capture()
    args=dict(model_requested="fixture-model",max_input_tokens=4096,max_output_tokens=512,timeout_ms=1000)
    b=v3.build_bundle(c,scope="MARKET",snapshot_id=overview_binding(c.view),tier="FAST")
    invoke(b.prompt,**args)
    assert len(observed)==1
    request,kwargs=observed[0]
    assert kwargs["provider"]=="fixture-provider"
    assert "quant:advisory:v3" in repr(request)
    assert "Skill digest" in json.loads(request.body)["instructions"] and "No tools" in json.loads(request.body)["instructions"]
    z=v3.build_bundle(c,scope="MARKET",snapshot_id=overview_binding(c.view),tier="ZERO")
    with pytest.raises(native.RunsError):
        invoke(z.prompt,**args)
    assert len(observed)==1

def test_aggregate_trigger_planner_no_per_candle_fanout():
    current=capture().view
    assert len(v3.plan_publication_review(current))==1
    assert v3.plan_publication_review(current,current,last_market_tick=current.tick_ms)==()
    unchanged=replace(current,source_publication_sha256="e"*64)
    assert v3.plan_publication_review(unchanged,current,last_market_tick=current.tick_ms)==()
    changed=replace(capture(divergence=True).view,source_publication_sha256="f"*64)
    planned=v3.plan_publication_review(changed,current,last_market_tick=current.tick_ms)
    assert len(planned)==1 and planned[0]["changed_symbols"]==("ETHUSDT",)
    assert planned[0]["scope"]=="MARKET"

def test_closed_volume_proxy_is_bound_and_missing_is_not_zero():
    from decimal import Decimal as D
    from quant_agent_bridge.market_summary_view import ClosedPriceHistory
    c=capture()
    receipt=c.cards["BTCUSDT"]["evaluation_receipt"]
    cutoff=receipt["bar_cutoff_venue_ms"]
    history=ClosedPriceHistory(cutoff,c.view.as_of_ms,tuple((i,D(100+i)) for i in range(6)))
    bars=[SimpleNamespace(end_ms=i,open=D(99+i),close=D(100+i),volume=D(2 if i==5 else 1))
          for i in range(6)]
    volume=v3.closed_bar_behavior(bars,history)
    assert volume[-1]=="UP_ELEVATED"
    c=replace(c,volume_by_symbol={"BTCUSDT":volume})
    b=v3.build_bundle(c,scope="MARKET",snapshot_id=overview_binding(c.view),tier="FAST")
    assert b.body["evidence"]["BTCUSDT.volume_behavior"]==["PROXY","UP_ELEVATED"]
    assert b.body["evidence"]["ETHUSDT.volume_behavior"]==["UNAVAILABLE",None]
    assert v3.closed_bar_behavior(bars[:-1],history) is None

def test_quality_funding_oi_divergence_reference_contract():
    c=capture()
    rows=tuple(replace(r,funding_rate="0.0002",funding_provenance="VENUE",
                       oi_base="1000",oi_delta_base="-30",oi_provenance="VENUE")
               if r.symbol=="BTCUSDT" else r for r in c.view.rows)
    c=replace(c,view=replace(c.view,rows=rows))
    b=v3.build_bundle(c,scope="MARKET",snapshot_id=overview_binding(c.view),tier="FAST")
    r=response(b.body)
    r["thesis"]={"text":"正资金费率与持仓减少并存，不宜推断增量买盘","refs":["BTCUSDT.funding","BTCUSDT.oi_delta"]}
    r["supporting_evidence"]=[{"text":"资金费率与持仓变化须结合价格验证","refs":["BTCUSDT.funding","BTCUSDT.oi_delta"]}]
    r["contradictory_evidence"]=[{"text":"持仓减少限制趋势延续解释","refs":["BTCUSDT.oi_delta"]}]
    r["numeric_refs"]=["BTCUSDT.oi_delta"]
    verified=v3.verify(BackendReply(json.dumps(r,ensure_ascii=False).encode(),"fixture-v1"),b,
                       model="fixture-v1",maximum=512,now_ms=NOW)
    assert verified["numbers"]=={"BTCUSDT.oi_delta":"-30"}
    assert "BTCUSDT.oi_delta=-30" in v3.review_lines(verified)[3]

def test_invalidation_and_missing_fail_closed():
    c=capture(status="INVALID")
    card=c.cards["BTCUSDT"]
    b=v3.build_bundle(c,scope="INSPECTION",snapshot_id=card["card_id"],symbol="BTCUSDT",tier="ZERO")
    assert b.body["core_status"]=="INVALID" and not b.body["analytical_eligible"]
    with pytest.raises(ValueError,match="ZERO_CALL"):
        v3.verify(backend(b.prompt,model_requested="fixture-v1"),b,model="fixture-v1",maximum=512,now_ms=NOW)
    assert "失效" in v3.deterministic_reason("INVALID")
    assert v3.route(scope="INSPECTION",status="SOURCE_BLOCKED",explicit=True)=="ZERO"
