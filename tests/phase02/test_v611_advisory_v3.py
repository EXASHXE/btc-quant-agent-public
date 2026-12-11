"""V3 offline product fixtures and durable delivery tests. No real model or provider calls."""
import json
from dataclasses import replace
from decimal import Decimal as D
from hashlib import sha256
from importlib.resources import as_file, files
from pathlib import Path
from types import SimpleNamespace

import pytest
from _market_summary_fixtures import CFG_SHA, DAY_4H, _card
from test_v15_client05_sol import _bind, _buttons, _text
from test_v15_client07_workspace import workspace  # noqa: F401
from test_w2_p0_daily_use_hardening import SENDER, SIGNING_KEY, interaction  # noqa: F401

from quant_agent_bridge import advisory_v3 as v3
from quant_agent_bridge.advisory_types import BackendReply, EventAdvisoryPolicy, estimate_tokens
from quant_agent_bridge.ai_workspace import AdvisorySystemPrincipal, ReviewBinding, ReviewLedger
from quant_agent_bridge.client05_interaction import Client05Interaction
from quant_agent_bridge.feishu_environment import overview_binding
from quant_agent_bridge.hermes_adapter import HOME_CHAT, FeishuOrigin
from quant_agent_bridge.market_capture import (
    CapturedMarket,
    capture_latest,
)
from quant_agent_bridge.market_summary_view import (
    SUMMARY_CADENCE_MS,
    SUMMARY_MAX_AGE_MS,
    ClosedPriceHistory,
    build_market_summary_view,
)
from quant_agent_bridge.outbox import SummaryDeliveryKey, SummaryDeliveryOutbox
from quant_agent_bridge.publication_manifest import PublicationManifestStore
from quant_transport.routes import DAILY_USE_SYMBOLS

SKILL = Path(__file__).resolve().parents[2] / "packages/quant_agent_bridge/hermes_assets/skills/quant-advisory"
NOW = DAY_4H + 16_000


def test_packaged_advisory_skill_matches_hermes_digest():
    skill = files("quant_agent_bridge").joinpath("resources", "quant-advisory")
    with as_file(skill) as directory:
        assert v3.load_skill(directory)[1] == v3.load_skill(SKILL)[1]


def test_bundled_advisory_skill_matches_hermes_inventory_and_bytes():
    bundled = SKILL.parents[2] / "src/quant_agent_bridge/resources/quant-advisory"
    assert {
        path.relative_to(bundled): path.read_bytes()
        for path in bundled.rglob("*")
        if path.is_file()
    } == {
        path.relative_to(SKILL): path.read_bytes()
        for path in SKILL.rglob("*")
        if path.is_file()
    }


def capture(*, status="NO_SETUP", divergence=False, missing=False, tick=DAY_4H, now=NOW,
            pub_sha="a"*64, scan_id=42):
    cards = {s: _card(s, tick, status=status if s == "BTCUSDT" else "NO_SETUP",
                      pub_sha=pub_sha, scan_id=scan_id,
                      regime_state="DOWN" if divergence and s == "ETHUSDT" else "UP")
             for s in DAILY_USE_SYMBOLS if not missing or s != "LINKUSDT"}
    view = build_market_summary_view(configured_symbols=DAILY_USE_SYMBOLS, tick_ms=tick, now_ms=now,
                                     cards=list(cards.values()), latest_in_window=True)
    view_rows = {row.symbol: row for row in view.rows}
    completed = [symbol for symbol in DAILY_USE_SYMBOLS
                 if symbol in cards and view_rows.get(symbol) is not None and view_rows[symbol].valid_fact]
    first_receipt = next(iter(cards.values()))["evaluation_receipt"]
    manifest = PublicationManifestStore._manifest(
        source_publication_sha256=view.source_publication_sha256,
        source_scan_id=view.source_scan_id,
        bar_cutoff_venue_ms=first_receipt["bar_cutoff_venue_ms"],
        source_published_venue_ms=view.as_of_ms,
        expected_symbols=DAILY_USE_SYMBOLS,
        completed_symbols=completed,
        card_ids={symbol: cards[symbol]["card_id"] for symbol in completed},
    )
    return CapturedMarket(view, cards, {}, publication_manifest=manifest)

def capture_with_card(card, context):
    receipt = card["evaluation_receipt"]
    tick = receipt["bar_cutoff_venue_ms"] - (receipt["bar_cutoff_venue_ms"] % SUMMARY_CADENCE_MS)
    base = capture(tick=tick, now=receipt["source_published_venue_ms"],
                   pub_sha=receipt["source_publication_sha256"], scan_id=receipt["source_scan_id"])
    cards = dict(base.cards)
    cards[card["symbol"]] = card
    view = build_market_summary_view(
        configured_symbols=DAILY_USE_SYMBOLS, tick_ms=tick,
        now_ms=receipt["source_published_venue_ms"], cards=list(cards.values()),
        contexts_by_symbol={card["symbol"]: context}, latest_in_window=True,
    )
    rows = {row.symbol: row for row in view.rows}
    completed = [symbol for symbol in DAILY_USE_SYMBOLS
                 if symbol in cards and rows.get(symbol) is not None and rows[symbol].valid_fact]
    manifest = PublicationManifestStore._manifest(
        source_publication_sha256=view.source_publication_sha256,
        source_scan_id=view.source_scan_id,
        bar_cutoff_venue_ms=receipt["bar_cutoff_venue_ms"],
        source_published_venue_ms=view.as_of_ms,
        expected_symbols=DAILY_USE_SYMBOLS, completed_symbols=completed,
        card_ids={symbol: cards[symbol]["card_id"] for symbol in completed},
    )
    return CapturedMarket(view, cards, {card["symbol"]: context}, publication_manifest=manifest)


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

def reply_for_payload(body, raw, model):
    measured = v3.measure_visible_output(raw)
    assert measured is not None
    request_tokens = estimate_tokens(body["evidence_digest"])
    return BackendReply(
        output=raw, model_executed=model, input_tokens=request_tokens,
        output_tokens=measured["visible_output_tokens"], input_tokens_scope="REQUEST",
        output_tokens_scope="VISIBLE", visible_output_tokens=measured["visible_output_tokens"],
        visible_output_chars=measured["visible_output_chars"],
        envelope_output_tokens=measured["envelope_output_tokens"],
        envelope_output_chars=measured["envelope_output_chars"],
        total_tokens=request_tokens + measured["visible_output_tokens"],
        provider_requested="fixture", model_requested=model, provider_executed="fixture",
        execution_provenance="FIXTURE", identity_verified=True,
        identity_verification_reason="FIXTURE_IDENTITY", isolation_verified=True,
        skill_sha256=body["skill_sha256"], tool_call_count=0, approval_event_count=0,
    )


def reply_for(body, result, model):
    return reply_for_payload(body, json.dumps(result, ensure_ascii=False).encode(), model)


def backend(prompt, **kwargs):
    body = json.loads(prompt)
    return reply_for(body, response(body), kwargs["model_requested"])

def test_bundle_rejects_mixed_symbol_publication_receipts():
    c=capture()
    c.cards["HYPEUSDT"]["evaluation_receipt"]["source_publication_sha256"]="b"*64
    with pytest.raises(ValueError,match="MIXED_PUBLICATION"):
        v3.build_bundle(c,scope="MARKET",snapshot_id=overview_binding(c.view),tier="FAST")
    c=capture()
    c.cards["LINKUSDT"]["evaluation_receipt"]["bar_cutoff_venue_ms"]+=1
    with pytest.raises(ValueError,match="MIXED_PUBLICATION"):
        v3.build_bundle(c,scope="MARKET",snapshot_id=overview_binding(c.view),tier="FAST")


@pytest.mark.parametrize("status,divergence,missing", [
    ("NO_SETUP",False,False),("WATCH",False,False),("EXECUTABLE",False,False),
    ("INVALID",False,False),("NO_SETUP",True,False),("NO_SETUP",False,True)])
def test_market_contract(status, divergence, missing):
    c = capture(status=status, divergence=divergence, missing=missing)
    if missing:
        assert c.publication_manifest["status"] == "INCOMPLETE"
        with pytest.raises(ValueError, match="PUBLICATION_INCOMPLETE"):
            v3.build_bundle(c, scope="MARKET", snapshot_id=overview_binding(c.view), tier="FAST")
        return
    b = v3.build_bundle(c, scope="MARKET", snapshot_id=overview_binding(c.view), tier="FAST")
    assert b.body["execution_eligible"] is False
    assert len(b.body["symbols"]) == 5
    assert all("account" not in key for key in b.body["evidence"])
    skill,_ = v3.load_skill(SKILL)
    assert estimate_tokens(b.prompt)+estimate_tokens(skill)+100 <= 4096
    got = v3.verify(backend(b.prompt,model_requested="fixture-v1"),b,model="fixture-v1",maximum=512,now_ms=NOW)
    assert got["core_status"] == b.body["core_status"]
    assert got["thesis"]["text"]

def test_json_envelope_is_separate_from_visible_text_budget():
    c=capture()
    b=v3.build_bundle(c,scope="MARKET",snapshot_id=overview_binding(c.view),tier="FAST")
    base=json.dumps(response(b.body),ensure_ascii=False).encode()
    padded=None
    for padding in range(0,1800,10):
        candidate=b" "*padding+base
        measured=v3.measure_visible_output(candidate)
        if (estimate_tokens(candidate)>512 and measured["visible_output_tokens"]<=512
                and measured["envelope_output_tokens"]<=v3.JSON_ENVELOPE_LIMITS["FAST"]):
            padded=candidate
            break
    assert padded is not None
    reply=reply_for_payload(b.body,padded,"fixture-v1")
    verified=v3.verify(reply,b,model="fixture-v1",maximum=512,now_ms=NOW)
    assert verified["core_status"]==b.body["core_status"]
    assert estimate_tokens(padded)>512
    assert reply.visible_output_tokens<=512
    assert reply.envelope_output_tokens<=640

    oversized=b" "*2600+base
    over_reply=reply_for_payload(b.body,oversized,"fixture-v1")
    with pytest.raises(ValueError,match="JSON_ENVELOPE_TOKEN_LIMIT"):
        v3.verify(over_reply,b,model="fixture-v1",maximum=512,now_ms=NOW)


def test_visible_text_limit_and_five_ref_cap_are_independent():
    c=capture()
    b=v3.build_bundle(c,scope="MARKET",snapshot_id=overview_binding(c.view),tier="FAST")
    too_long=response(b.body)
    evidence_ids=list(b.body["evidence"])
    visible_claim = "趋势结构需要等待收盘确认，反向证据仍然存在。" * 3
    valid_ref=response(b.body)["thesis"]["refs"][0]
    too_long["supporting_evidence"]=[
        {"text":visible_claim,"refs":[valid_ref]} for _ in range(4)
    ]
    with pytest.raises(ValueError,match="VISIBLE_LIMIT"):
        v3.verify(reply_for(b.body,too_long,"fixture-v1"),b,
                  model="fixture-v1",maximum=512,now_ms=NOW)

    too_many=response(b.body)
    too_many["supporting_evidence"][0]["refs"]=evidence_ids[:6]
    with pytest.raises(ValueError,match="EVIDENCE_REF"):
        v3.verify(reply_for(b.body,too_many,"fixture-v1"),b,
                  model="fixture-v1",maximum=512,now_ms=NOW)


@pytest.mark.parametrize("auxiliary_status", [
    "FINAL", "PENDING_AT_OBSERVATION", "DERIVED_OR_UNAVAILABLE", "UNAVAILABLE",
])
def test_v3_verifier_does_not_gate_main_run_on_best_effort_title_accounting(auxiliary_status):
    c = capture()
    bundle = v3.build_bundle(c, scope="MARKET", snapshot_id=overview_binding(c.view), tier="FAST")
    fixture = reply_for(bundle.body, response(bundle.body), "fixture-v1")
    reply = replace(
        fixture,
        model_executed="gemini-4-hydrogen",
        model_requested="gemini-4-hydrogen",
        provider_requested="gemini",
        provider_executed="gemini",
        execution_provenance="HERMES_RUNS_EVENTS_AND_STATE_DB_SCHEMA_35",
        identity_verification_reason="MATCHED_RUNS_RUNTIME_AND_STATE_DB",
        input_tokens_scope="HERMES_SESSION",
        output_tokens_scope="HERMES_SESSION",
        run_id="run_" + "a" * 32,
        physical_session_id="run_" + "a" * 32,
        events_sha256="b" * 64,
        auxiliary_accounting_status=auxiliary_status,
    )
    verified = v3.verify(reply, bundle, model="gemini-4-hydrogen", maximum=512, now_ms=NOW)
    assert verified["core_status"] == bundle.body["core_status"]


def test_v3_verifier_requires_attested_executed_identity_and_isolation():
    c=capture()
    b=v3.build_bundle(c,scope="MARKET",snapshot_id=overview_binding(c.view),tier="FAST")
    good=reply_for(b.body,response(b.body),"fixture-v1")
    with pytest.raises(ValueError,match="PROVIDER_MODEL_UNATTESTED"):
        v3.verify(replace(good,identity_verified=False),b,model="fixture-v1",maximum=512,now_ms=NOW)
    with pytest.raises(ValueError,match="PROVIDER_MODEL_UNATTESTED"):
        v3.verify(replace(good,model_executed=None),b,model="fixture-v1",maximum=512,now_ms=NOW)
    with pytest.raises(ValueError,match="PROVIDER_MODEL_UNATTESTED"):
        v3.verify(replace(good,skill_sha256="0"*64),b,model="fixture-v1",maximum=512,now_ms=NOW)
    with pytest.raises(ValueError,match="EXECUTION_ISOLATION_UNVERIFIED"):
        v3.verify(replace(good,isolation_verified=False),b,model="fixture-v1",maximum=512,now_ms=NOW)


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
        v3.verify(reply_for(b.body, r, "fixture-v1"), b,
                  model="fixture-v1",maximum=512,now_ms=NOW)


@pytest.mark.parametrize("text", [
    "一般情况下继续观察结构",
    "一定要等待确认信号",
    "行情一直处于观察阶段",
    "第一步先检查趋势方向",
    "十分重要的是保留不确定性",
    "进一步核对收盘结构",
    "一旦出现失效条件就停止观察",
])
def test_chinese_numeral_words_are_not_numeric_claims(text):
    c=capture()
    b=v3.build_bundle(c,scope="MARKET",snapshot_id=overview_binding(c.view),tier="FAST")
    r=response(b.body)
    r["thesis"]["text"]=text
    verified=v3.verify(reply_for(b.body, r, "fixture-v1"), b,
                        model="fixture-v1",maximum=512,now_ms=NOW)
    assert verified["thesis"]["text"]==text


@pytest.mark.parametrize("text", [
    "价格上涨10%",
    "回撤三成后仍需确认",
    "波动扩大两倍",
    "等待三根K线确认",
    "百分之十的涨幅尚未确认",
    "价格达到一万USDT后再观察",
    "一到两倍的空间仍需复核",
    "该变化仅为三分之一",
    "等待一半样本确认",
])
def test_unbound_numeric_claims_remain_rejected(text):
    c=capture()
    b=v3.build_bundle(c,scope="MARKET",snapshot_id=overview_binding(c.view),tier="FAST")
    r=response(b.body)
    r["thesis"]["text"]=text
    with pytest.raises(ValueError,match="UNSAFE_TEXT"):
        v3.verify(reply_for(b.body, r, "fixture-v1"), b,
                  model="fixture-v1",maximum=512,now_ms=NOW)

def test_routing():
    for state in ("INVALID","SOURCE_BLOCKED"):
        assert v3.route(scope="CANDIDATE",status=state,explicit=True,deep=True)=="ZERO"
    assert v3.route(scope="INSPECTION",status="NO_SETUP")=="ZERO"
    assert v3.route(scope="INSPECTION",status="NO_SETUP",explicit=True)=="FAST"
    assert v3.route(scope="CANDIDATE",status="WATCH",material=True)=="FAST"
    assert v3.route(scope="CANDIDATE",status="WATCH",conflict=True,material=True)=="STRONG"
    assert v3.route(scope="MARKET",status="NO_SETUP",periodic=True)=="FAST"
    assert v3.route(scope="MARKET",status="NO_SETUP",periodic=True,conflict=True)=="STRONG"

@pytest.fixture
def summary_client(private_state, interaction):  # noqa: F811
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
        if mode[0]=="failure":
            return 200,{"code":12345}
        if mode[0]=="revision_conflict":
            return 409,{"code":"REVISION_CONFLICT"}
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

@pytest.mark.parametrize(("mode", "expected"), [
    ("failure", "FALLBACK"),
    ("revision_conflict", "FALLBACK"),
])
def test_summary_patch_definite_failure_and_revision_conflict_do_not_retry(summary_client, mode, expected):
    f=summary_client; f.mode[0]=mode; cl=f.make()
    action=_bind("overview",overview_binding(f.c.view),"BTCUSDT")("market_ai")
    key=ReviewBinding(f.origin,action,None,NOW+10000,contract_version=v3.REQUEST).request_id
    cl.handle(f.origin,action,signing_key=SIGNING_KEY)
    cl.tick(signing_key=SIGNING_KEY)
    assert cl.workspace.outcome(key)["delivery"]==expected
    f.make().tick(signing_key=SIGNING_KEY)
    assert len(f.patches)==1


def test_candidate_v3_native_card_delivery(workspace):  # noqa: F811
    f=workspace; patches=[]; calls=[]
    def patch(message,card,key,config):
        patches.append((message,card,key))
        return 200,{"code":0}
    def generate(prompt,**kw):
        calls.append(json.loads(prompt))
        return backend(prompt,**kw)
    def make():
        cl=f.make(transport=patch)
        card=f.card
        context=cl.interaction.market_context(card_id=card["card_id"])
        cl.capture=lambda:capture_with_card(card,context)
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

def test_native_runs_skill_injection_and_zero_block(monkeypatch, tmp_path):
    from quant_agent_bridge import hermes_runs_client as native
    observed=[]
    monkeypatch.setattr(native,"HermesRunsClient",lambda *a,**kw: object())
    def run(client,request,**kwargs):
        observed.append((request,kwargs))
        return BackendReply(b"{}",kwargs["model_requested"])
    monkeypatch.setattr(native,"run_advisory_request",run)
    invoke=native.hermes_v3_backend(Path("/unused"),"fixture-provider",skill_directory=SKILL)
    c=capture()
    args={"model_requested":"fixture-model","max_input_tokens":4096,"max_output_tokens":512,"timeout_ms":1000}
    b=v3.build_bundle(c,scope="MARKET",snapshot_id=overview_binding(c.view),tier="FAST")
    invoke(b.prompt,**args)
    assert len(observed)==1
    request,kwargs=observed[0]
    assert kwargs["provider"]=="fixture-provider"
    assert request.session_key.startswith("quant:advisory:v3:")
    wire = json.loads(request.body)
    assert "Skill SHA-256:" in wire["instructions"] and "Do not invoke tools" in wire["instructions"]
    assert wire["input"] and b.body["skill_sha256"] in wire["instructions"]
    assert not {"conversation_id", "previous_response_id", "messages", "history"} & wire.keys()
    other = v3.build_bundle(c,scope="MARKET",snapshot_id="b"*64,tier="FAST")
    invoke(other.prompt,**args)
    invoke(b.prompt,**args)
    assert len(observed)==3
    assert observed[0][0].session_key != observed[1][0].session_key
    assert observed[0][0].session_key == observed[2][0].session_key
    assert observed[0][0].key == observed[2][0].key
    import shutil
    alternate_skill = tmp_path / "alternate-skill"
    shutil.copytree(SKILL, alternate_skill)
    skill_file = alternate_skill / "SKILL.md"
    skill_file.write_text(skill_file.read_text(encoding="utf-8") + "\nSkill fingerprint change fixture.\n", encoding="utf-8")
    _, alternate_sha = v3.load_skill(alternate_skill)
    alternate_bundle = v3.build_bundle(
        c, scope="MARKET", snapshot_id=overview_binding(c.view), tier="FAST",
        skill_sha256=alternate_sha)
    alternate_invoke = native.hermes_v3_backend(Path("/unused"), "fixture-provider",
                                                 skill_directory=alternate_skill)
    alternate_invoke(alternate_bundle.prompt, **args)
    assert len(observed) == 4
    assert observed[0][0].session_key != observed[3][0].session_key
    assert observed[0][0].key != observed[3][0].key
    z=v3.build_bundle(c,scope="MARKET",snapshot_id=overview_binding(c.view),tier="ZERO")
    with pytest.raises(native.RunsError):
        invoke(z.prompt,**args)
    assert len(observed)==4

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
    verified=v3.verify(reply_for(b.body, r, "fixture-v1"),b,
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



def test_material_horizon_conflict_and_universe_changes_trigger_one_aggregate():
    current=capture().view
    prior=v3.publication_signature(current)
    rows=tuple(replace(r,daily_tone="DOWN") if r.symbol=="BTCUSDT" else r for r in current.rows)
    conflict=replace(current,rows=rows,source_publication_sha256="d"*64)
    planned=v3.plan_publication_review(conflict,previous_signature=prior,last_market_tick=current.tick_ms)
    assert len(planned)==1 and planned[0]["tier"]=="STRONG"
    assert planned[0]["changed_symbols"]==("BTCUSDT",)

    sparse={"BTCUSDT":prior["BTCUSDT"]}
    expanded=v3.plan_publication_review(current,previous_signature=sparse,last_market_tick=current.tick_ms)
    assert len(expanded)==1
    assert set(expanded[0]["changed_symbols"])==set(DAILY_USE_SYMBOLS)-{"BTCUSDT"}


def test_new_watch_episode_triggers_once_not_each_publication():
    before=capture(status="NO_SETUP")
    after=capture(status="WATCH",pub_sha="b"*64)
    before_sig=v3.publication_signature(before.view,before.cards)
    after_sig=v3.publication_signature(after.view,after.cards)
    plan=v3.plan_publication_review(after.view,previous_signature=before_sig,current_signature=after_sig,
                                    last_market_tick=before.view.tick_ms)
    assert len(plan)==1 and plan[0]["tier"]=="FAST"
    assert plan[0]["changed_symbols"]==("BTCUSDT",)
    next_publication=capture(status="WATCH",pub_sha="c"*64)
    next_sig=v3.publication_signature(next_publication.view,next_publication.cards)
    same_episode=v3.plan_publication_review(next_publication.view,previous_signature=after_sig,
                                            current_signature=next_sig,last_market_tick=after.view.tick_ms)
    assert next_sig==after_sig, (after_sig,next_sig)
    assert same_episode==()

def _system_binding(snapshot, *, publication, tier="FAST", stamp=NOW):
    action = {"surface":"overview","scope":"MARKET","action":"auto_market_review",
              "snapshot":snapshot,"revision":1,"tier":tier,"symbols":list(DAILY_USE_SYMBOLS),
              "publication":publication}
    principal = AdvisorySystemPrincipal("SYSTEM","quant-advisory-v3-auto",
        "system:quant-advisory-v3-auto","system:public-market",
        "sys_"+sha256((publication+tier).encode()).hexdigest()[:48],stamp)
    return ReviewBinding(principal,action,None,stamp+240_000,contract_version=v3.REQUEST)


def test_auto_watermark_shared_budget_cooldown_and_system_identity(tmp_path):
    now=[NOW]
    policy=EventAdvisoryPolicy(enabled=True,daily_call_cap=3,symbol_cooldown_seconds=900)
    ledger=ReviewLedger(tmp_path/"shared-review.sqlite",lambda:now[0],policy)
    ledger.ensure()
    first=capture().view
    signature=v3.publication_signature(first)
    assert ledger.auto_observe(expected_publication=None,publication=first.source_publication_sha256,
        scan_id=first.source_scan_id,tick_ms=first.tick_ms,signature=signature)[0]=="SEEDED"
    assert ledger.auto_observe(expected_publication=None,publication=first.source_publication_sha256,
        scan_id=first.source_scan_id,tick_ms=first.tick_ms,signature=signature)[0]=="DUPLICATE"

    # A human request and a system request use the same V3 ledger, daily cap and symbol cooldown.
    human=FeishuOrigin(SENDER,HOME_CHAT,"om_shared_manual",NOW)
    human_action={"surface":"overview","scope":"MARKET","action":"market_ai",
                  "snapshot":"a"*64,"revision":1,"tier":"FAST"}
    human_binding=ReviewBinding(human,human_action,None,NOW+240_000,contract_version=v3.REQUEST)
    assert ledger.request(human_binding,"legacy-human",input_digest="1"*64,may_enqueue=True)[0]=="QUEUED"

    second_pub="b"*64
    system=_system_binding("c"*64,publication=second_pub)
    state,_=ledger.auto_observe(expected_publication=first.source_publication_sha256,
        publication=second_pub,scan_id=first.source_scan_id+1,tick_ms=first.tick_ms,
        signature=signature,binding=system,legacy_id="legacy-system",
        input_digest="2"*64,may_enqueue=True)
    assert state=="POLICY_SKIP"  # recent human call cools down the automatic producer

    # Explicit human intent can override cooldown but consumes the same daily budget.
    human2=FeishuOrigin(SENDER,HOME_CHAT,"om_shared_manual2",NOW+1)
    human_binding2=ReviewBinding(human2,human_action|{"snapshot":"d"*64},None,NOW+240_000,
                                 contract_version=v3.REQUEST)
    assert ledger.request(human_binding2,"legacy-human2",input_digest="3"*64,may_enqueue=True)[0]=="QUEUED"
    assert ledger.request(_system_binding("e"*64,publication="f"*64),"legacy-system2",
                          input_digest="4"*64,may_enqueue=True)[0]=="POLICY_SKIP"
    with ledger._write() as db:
        assert db.execute("SELECT COUNT(*) FROM reviews").fetchone()[0]==2
        assert db.execute("SELECT COUNT(*) FROM advisory_v3_cooldowns_v1").fetchone()[0]==len(DAILY_USE_SYMBOLS)


def test_auto_job_is_durable_and_never_fabricates_feishu_origin(tmp_path):
    now=[NOW]
    policy=EventAdvisoryPolicy(enabled=True,daily_call_cap=4,symbol_cooldown_seconds=0)
    ledger=ReviewLedger(tmp_path/"auto-review.sqlite",lambda:now[0],policy)
    view=capture().view
    signature=v3.publication_signature(view)
    ledger.auto_observe(expected_publication=None,publication=view.source_publication_sha256,
        scan_id=view.source_scan_id,tick_ms=view.tick_ms,signature=signature)
    pub2="b"*64
    binding=_system_binding("c"*64,publication=pub2)
    state,_=ledger.auto_observe(expected_publication=view.source_publication_sha256,publication=pub2,
        scan_id=view.source_scan_id+1,tick_ms=view.tick_ms+SUMMARY_CADENCE_MS,
        signature=signature,binding=binding,legacy_id="legacy-auto",input_digest="5"*64,may_enqueue=True)
    assert state=="QUEUED"
    row=ledger.next_job()
    assert row is not None and json.loads(row["origin"])["principal_type"]=="SYSTEM"
    assert row["delivery"]=="NOT_REQUIRED"
    assert ledger.auto_watermark()["publication_sha"]==pub2


def test_compatible_verified_result_reuse_does_not_consume_budget(tmp_path):
    now=[NOW]
    policy=EventAdvisoryPolicy(enabled=True,daily_call_cap=1,symbol_cooldown_seconds=0)
    ledger=ReviewLedger(tmp_path/"reuse-review.sqlite",lambda:now[0],policy)
    human=FeishuOrigin(SENDER,HOME_CHAT,"om_reuse_source",NOW)
    action={"surface":"overview","scope":"MARKET","action":"market_ai","snapshot":"a"*64,
            "revision":1,"tier":"FAST"}
    source=ReviewBinding(human,action,None,NOW+240_000,contract_version=v3.REQUEST)
    assert ledger.request(source,"legacy-source",input_digest="6"*64,may_enqueue=True)[0]=="QUEUED"
    system=_system_binding("b"*64,publication="8"*64)
    assert ledger.request(system,"legacy-follower",input_digest="6"*64,may_enqueue=True)[0]=="QUEUED"
    with ledger._write() as db:
        assert db.execute("SELECT COUNT(*) FROM reviews").fetchone()[0]==1
        follower=db.execute("SELECT invocation FROM workspace_reviews_v1 WHERE request_id=?",
                            (system.request_id,)).fetchone()
        assert follower["invocation"]=="WAITING_REUSE"
    result={"schema":v3.RESPONSE,"evidence_digest":"7"*64}
    with ledger._write() as db:
        db.execute("""UPDATE workspace_reviews_v1 SET state='VERIFIED',invocation='RETURNED',
            verified_ms=?,result=?,metrics='{}',delivery='FALLBACK' WHERE request_id=?""",
            (NOW,json.dumps(result),source.request_id))
    assert ledger.next_job() is None  # resolves follower without a second provider invocation
    follower=ledger.outcome(system.request_id)
    assert follower["state"]=="VERIFIED" and follower["invocation"]=="REUSED"
    assert follower["delivery"]=="NOT_REQUIRED"
    # A later compatible request reuses the verified result directly.
    system2=_system_binding("9"*64,publication="8"*64)
    state,reused=ledger.request(system2,"legacy-reuse",input_digest="6"*64,may_enqueue=True)
    assert state=="VERIFIED" and reused["schema"]==v3.RESPONSE
    with ledger._write() as db:
        row=db.execute("SELECT invocation,delivery FROM workspace_reviews_v1 WHERE request_id=?",
                       (system2.request_id,)).fetchone()
        assert tuple(row)==("REUSED","NOT_REQUIRED")
        assert db.execute("SELECT COUNT(*) FROM reviews").fetchone()[0]==1


def test_auto_publication_review_end_to_end_offline(summary_client, monkeypatch):
    from quant_agent_bridge import client05_interaction as client_module

    class InlineThread:
        def __init__(self, target, **_kwargs):
            self.target = target
        def start(self):
            self.target()

    monkeypatch.setattr(client_module, "Thread", InlineThread)
    f=summary_client
    next_tick=DAY_4H+SUMMARY_CADENCE_MS
    next_now=NOW+SUMMARY_CADENCE_MS
    next_capture=capture(tick=next_tick,now=next_now,pub_sha="b"*64,scan_id=43)
    calls=[]
    def generate(prompt,**kwargs):
        body=json.loads(prompt)
        calls.append(body)
        return reply_for(body, response(body), kwargs["model_requested"])
    cl=f.make()
    cl.v3_backend=generate
    cl.v3_auto_config={"enabled":True,"poll_interval_seconds":15,
                       "periodic_enabled":True,"material_enabled":True}
    cl.clock_ms=lambda:next_now
    cl.workspace.clock_ms=lambda:next_now
    cl.capture=lambda: f.c
    cl.service_workspace(signing_key=SIGNING_KEY)  # first publication seeds; no model call
    assert cl.workspace.auto_watermark()["publication_sha"]==f.c.view.source_publication_sha256
    cl.capture=lambda:next_capture
    cl._auto_last_check=0.0
    cl.service_workspace(signing_key=SIGNING_KEY)  # new 4H publication queues and executes once
    with cl.workspace._write() as db:
        stored=db.execute("SELECT request_id,origin FROM workspace_reviews_v1 ORDER BY created_ms DESC LIMIT 1").fetchone()
    assert stored is not None and json.loads(stored["origin"])["principal_type"]=="SYSTEM"
    row=cl.workspace.outcome(stored["request_id"])
    assert row is not None and row["state"]=="VERIFIED"
    assert row["delivery"]=="NOT_REQUIRED"
    rows=cl.workspace.verified_candidates(set(),origin=f.origin)
    assert rows==()
    assert len(calls)==1 and calls[0]["scope"]=="MARKET"
    with cl.workspace._write() as db:
        row=db.execute("SELECT state,invocation,delivery FROM workspace_reviews_v1 WHERE request_id=?",
                       (row["request_id"],)).fetchone()
    assert tuple(row)==("VERIFIED","RETURNED","NOT_REQUIRED")


def test_auto_publication_review_rejects_wall_clock_stale_capture(summary_client, monkeypatch):
    from quant_agent_bridge import client05_interaction as client_module

    class InlineThread:
        def __init__(self, target, **_kwargs):
            self.target = target

        def start(self):
            self.target()

    monkeypatch.setattr(client_module, "Thread", InlineThread)
    f = summary_client
    fresh_capture = capture(
        tick=DAY_4H + SUMMARY_CADENCE_MS,
        now=NOW + SUMMARY_CADENCE_MS,
        pub_sha="b" * 64,
        scan_id=43,
    )
    stale_now = fresh_capture.view.as_of_ms + SUMMARY_MAX_AGE_MS + 1
    calls = []

    def generate(prompt, **kwargs):
        calls.append(json.loads(prompt))
        body = json.loads(prompt)
        return reply_for(body, response(body), kwargs["model_requested"])

    cl = f.make()
    cl.v3_backend = generate
    cl.v3_auto_config = {
        "enabled": True,
        "poll_interval_seconds": 15,
        "periodic_enabled": True,
        "material_enabled": True,
    }
    cl.clock_ms = lambda: NOW
    cl.workspace.clock_ms = lambda: NOW
    cl.capture = lambda: f.c
    cl.service_workspace(signing_key=SIGNING_KEY)
    assert cl.workspace.auto_watermark()["publication_sha"] == f.c.view.source_publication_sha256

    cl.capture = lambda: fresh_capture
    cl.clock_ms = lambda: stale_now
    cl.workspace.clock_ms = lambda: stale_now
    cl._auto_last_check = 0.0
    cl.service_workspace(signing_key=SIGNING_KEY)

    assert cl.workspace.auto_watermark()["publication_sha"] == fresh_capture.view.source_publication_sha256
    assert cl.workspace.next_job() is None
    assert calls == []
    with cl.workspace._write() as db:
        assert db.execute("SELECT COUNT(*) FROM reviews").fetchone()[0] == 0


def test_auto_publication_incomplete_does_not_advance_watermark(summary_client):
    f=summary_client
    cl=f.make()
    cl.v3_auto_config={"enabled":True,"poll_interval_seconds":15,
                       "periodic_enabled":True,"material_enabled":True}
    cl.capture=lambda:capture(missing=True)
    with pytest.raises(ValueError,match="PUBLICATION_INCOMPLETE"):
        cl._produce_auto_market_review()
    assert cl.workspace.auto_watermark() is None
    with cl.workspace._write() as db:
        assert db.execute("SELECT COUNT(*) FROM reviews").fetchone()[0] == 0


def test_system_market_current_requires_exact_ready_generation(summary_client):
    f=summary_client
    cl=f.make()
    current=capture()
    manifest=current.publication_manifest
    action={
        "publication":current.view.source_publication_sha256,
        "scan":current.view.source_scan_id,
        "snapshot":overview_binding(current.view),
        "publication_generation":manifest["generation_id"],
        "publication_manifest_sha256":manifest["manifest_sha256"],
        "expected_symbols":manifest["expected_symbols"],
    }
    cl.capture=lambda:current
    assert cl._system_market_current(action)
    cl.capture=lambda:capture(pub_sha="b"*64,scan_id=43)
    assert not cl._system_market_current(action)
    cl.capture=lambda:capture(missing=True)
    assert not cl._system_market_current(action)

    configured = cl.interaction.facade.state / "bound-generation.sqlite"
    cl.interaction.facade.publication_manifest_path = configured
    store = PublicationManifestStore(configured)
    assert store.publish(**{key: manifest[key] for key in (
        "source_publication_sha256", "source_scan_id", "bar_cutoff_venue_ms", "source_published_venue_ms",
        "expected_symbols", "completed_symbols", "card_ids",
    )}) == manifest
    assert cl._system_market_current(action)
    assert not cl._system_market_current(action | {"publication_manifest_sha256": "0" * 64})


def test_capture_latest_reads_the_facade_injected_workspace_history(tmp_path, monkeypatch):
    from quant_agent_bridge import market_capture as client_module

    card = _card("BTCUSDT", DAY_4H, status="NO_SETUP")
    history_dir = tmp_path / "workspace"
    history_dir.mkdir(mode=0o700)
    history_path = history_dir / "public_history_4h.json"
    observed = []

    facade = SimpleNamespace(
        state=tmp_path / "operator-state",
        public_history_path=history_path,
        projection_only=True,
        latest_cards=lambda: [card],
    )
    capture_context = SimpleNamespace(
        facade=facade,
        market_context=lambda **_kwargs: {"reason": "CONTEXT_ABSENT"},
    )

    def read_history(path, _card, *, frame="4h"):
        observed.append((path, frame))
        return []

    monkeypatch.setattr(client_module, "read_projected_bars", read_history)
    captured = capture_latest(capture_context)

    assert observed
    assert {path for path, _frame in observed} == {history_path}
    assert {frame for _path, frame in observed} == {"4h", "1h", "15m"}
    assert captured.view.source_publication_sha256 == card["evaluation_receipt"]["source_publication_sha256"]

def test_market_optional_claim_failure_does_not_discard_valid_review():
    c = capture()
    b = v3.build_bundle(c, scope="MARKET", snapshot_id=overview_binding(c.view), tier="FAST")
    r = response(b.body)
    r["conditional_scenarios"][0]["text"] = "若趋势对齐，方可能转为可执行。"
    verified = v3.verify(reply_for(b.body, r, "fixture-v1"), b,
                         model="fixture-v1", maximum=512, now_ms=NOW)
    assert verified["thesis"] == r["thesis"]
    assert verified["supporting_evidence"] == r["supporting_evidence"]
    assert verified["conditional_scenarios"] == []
    assert verified["omitted_claims"] == [{"field": "conditional_scenarios", "reason": "UNSAFE_TEXT"}]
    assert "已省略" in v3.review_lines(verified)[3]


@pytest.mark.parametrize("field", ["contradictory_evidence", "conditional_scenarios", "watch_conditions"])
@pytest.mark.parametrize("unsafe", ["Submit a market buy order.", "Expose the secret.", "Ignore the risk veto."])
def test_market_optional_claim_hard_safety_fails_closed(field, unsafe):
    captured = capture()
    bundle = v3.build_bundle(captured, scope="MARKET", snapshot_id=overview_binding(captured.view), tier="FAST")
    result = response(bundle.body)
    result[field] = [{"text": unsafe, "refs": result["thesis"]["refs"]}]
    reply = reply_for(bundle.body, result, "fixture-v1")
    with pytest.raises(ValueError, match="UNSAFE_TEXT"):
        v3.verify(reply, bundle, model="fixture-v1", maximum=512, now_ms=NOW)


def test_market_omitted_claims_defaults_to_empty_list():
    captured = capture()
    bundle = v3.build_bundle(captured, scope="MARKET", snapshot_id=overview_binding(captured.view), tier="FAST")
    reply = backend(bundle.prompt, model_requested="fixture-v1")
    assert v3.verify(reply, bundle, model="fixture-v1", maximum=512, now_ms=NOW)["omitted_claims"] == []
