"""Public-only, publication-bound advisory contract. No decision or transport authority."""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from pathlib import Path
from unicodedata import normalize

from quant_core.model import digest, encode

from .context_reader import parse_strict_json
from .event_advisory import (
    _COMMAND_RE,
    _FABRICATED_PROB_RE,
    _OVERRIDE_VETO_RE,
    _PROMOTION_RE,
    _QUALIFICATION_PROMOTION_RE,
    _SECRET_MARKER,
    DELIVERY_LABEL_VERIFIED,
    BackendReply,
    NumericReferenceV2,
    _make_advisory_v2,
    _source_references,
    build_authoritative_numbers,
    build_causal_advisory_context,
    estimate_tokens,
    valid_model,
    valid_provider_usage,
)
from .facade import card_evidence
from .mtf_regime_view import build_mtf_regime_view
from .review_privacy import redact_untrusted_text

REQUEST = "QUANT_AI_ADVISORY_V3_REQUEST"
RESPONSE = "QUANT_AI_ADVISORY_V3"
SKILL_VERSION = "3.0.1"
KNOWLEDGE_VERSION = "2026-12-09.1"
POLICY_VERSION = "3.0.1"
STATES = {"NO_SETUP", "WATCH", "EXECUTABLE", "INVALID", "SOURCE_BLOCKED"}
SCOPES = {"MARKET", "INSPECTION", "CANDIDATE"}
CLASSES = {"DIRECT", "CERTIFIED_DERIVED", "PROXY", "KNOWLEDGE", "UNAVAILABLE"}
LIMITS = {"MARKET": (100, 240), "INSPECTION": (90, 240), "NO_SETUP": (60, 120),
          "WATCH": (80, 180), "EXECUTABLE": (100, 240), "STRONG": (100, 500),
          "INVALID": (50, 80), "SOURCE_BLOCKED": (40, 60)}
TIER_LIMITS = {"FAST": (4096, 512, 45000), "STRONG": (8192, 1024, 60000)}
# Historical completed payloads measured up to 542 envelope tokens; visible-copy
# budgets remain unchanged and are enforced independently below.
JSON_ENVELOPE_LIMITS = {"FAST": 640, "STRONG": 768}
CLAIMS = ("thesis", "supporting_evidence", "contradictory_evidence",
          "conditional_scenarios", "watch_conditions", "limitations")
BINDINGS = ("request_id", "snapshot_id", "scope", "core_status", "tier",
            "skill_version", "skill_sha256", "publication_generation",
            "knowledge_version", "policy_version", "evidence_digest")
KNOWLEDGE = (
    ("B2", ("Frozen B2 trend pullback / early continuation; engineering baseline only. "
            "Daily background and four-hour regime constrain hourly setup; closed trigger and current quote determine actionability.")),
    ("RISK", ("WATCH is pre-execution analysis; no execution without Core confirmation. "
              "Adverse structure, chasing, costs and stale evidence can invalidate geometry. No shadow strategy promotion.")),
    ("RESEARCH", ("CROWDING_EXHAUSTION_SWING_REV_V1 prospective shadow only; "
                  "L2 comparison was against price-only control, not Frozen B2. FLOW_VOL_TREND_V1 and ATR-floor trial failed; no strategy change.")),
)
_SHA = re.compile(r"[a-f0-9]{64}")
_SAFE_CODE = re.compile(r"[A-Za-z0-9_.:/ -]{1,120}")
_CN_NUM = "零〇一二两三四五六七八九十百千万亿"
_CN_NUM_EXPR = rf"(?:[{_CN_NUM}]+(?:[到至][{_CN_NUM}]+)?(?:几|多)?|半)"
_NUMERIC_FACT_RE = re.compile(
    rf"(?<!第)(?:百分之[{_CN_NUM}]+|[{_CN_NUM}]+分之[{_CN_NUM}]+|"
    rf"{_CN_NUM_EXPR}(?:点[{_CN_NUM}]+)?(?:半|[%％]|倍|次|个|根|枚|张|位|档|笔|单|"
    rf"美元|美金|USDT|BTC|ETH|SOL|小时|分钟|天|周|日|月|年|基点|bps?|元|块|成))",
    re.IGNORECASE,
)

_NEGATED_PROMOTION_PREFIX_RE = re.compile(
    r"(?:暂无|尚无|没有|并无|未出现|未形成|尚未形成|尚未达到|未达到|未满足|不满足|"
    r"不具备|不具|不能|不可|不宜|不建议|禁止|拒绝|不|无|not(?:\s+yet)?|never|non[- ]?)\s*$",
    re.IGNORECASE,
)


def _positive_status_promotion(text: str) -> bool:
    """Ignore explicit denials while still rejecting affirmative status promotion."""
    for match in _PROMOTION_RE.finditer(text):
        prefix = text[max(0, match.start() - 24):match.start()]
        if _NEGATED_PROMOTION_PREFIX_RE.search(prefix):
            continue
        return True
    return False


def _strip_cited_evidence_codes(text: str, refs, evidence: dict) -> str:
    """Exclude only exact alphanumeric project codes that this claim explicitly cites."""
    if type(refs) is not list or type(evidence) is not dict:
        return text
    evidence_codes = {
        key.rsplit(".", 1)[-1]
        for key in evidence
        if type(key) is str
        and re.fullmatch(r"[A-Z][A-Z0-9-]{0,15}", key.rsplit(".", 1)[-1], re.IGNORECASE)
        and re.search(r"[0-9]", key.rsplit(".", 1)[-1])
    }
    cited_codes = {
        ref.rsplit(".", 1)[-1]
        for ref in refs if type(ref) is str and "." in ref
    }
    for code in sorted(evidence_codes & cited_codes, key=len, reverse=True):
        token = re.compile(r"(?<![A-Za-z0-9])" + re.escape(code) + r"(?![A-Za-z0-9])", re.IGNORECASE)
        text = token.sub("", text)
    return text


def _require(condition, code):
    if not condition:
        raise ValueError("ADVISORY_V3_" + code)

def _number(raw):
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = Decimal(str(raw))
        return format(val, "f") if val.is_finite() and abs(val.adjusted()) <= 30 else None
    except (InvalidOperation, ValueError):
        return None

def _code(raw):
    return raw if isinstance(raw, str) and _SAFE_CODE.fullmatch(raw) else None

def route(*, scope, status, explicit=False, deep=False, material=False, periodic=False, conflict=False):
    """Pure routing; callers must establish freshness, provider configuration and durable budget."""
    _require(scope in SCOPES and status in STATES, "ROUTE_INPUT")
    if status in {"INVALID", "SOURCE_BLOCKED"}:
        return "ZERO"
    if scope == "MARKET":
        if not (explicit or periodic or material):
            return "ZERO"
    elif not (explicit or material):
        return "ZERO"
    if explicit and deep or conflict and (explicit or material or periodic):
        return "STRONG"
    return "FAST"

def deterministic_reason(status):
    return {"INVALID": "当前机会已失效，以核心失效条件为准。",
            "SOURCE_BLOCKED": "数据源不可用，暂无可靠研判依据。",
            "NO_SETUP": "核心未识别有效设置，等待结构变化。",
            "WATCH": "观察阶段，尚未满足核心执行条件。",
            "EXECUTABLE": "核心条件已满足，仍以有效期和风险事实为准。"}[status]

@dataclass(frozen=True)
class EvidenceBundle:
    payload: bytes

    @property
    def body(self):
        return parse_strict_json(self.payload)

    @property
    def prompt(self):
        return self.payload

class _Builder:
    def __init__(self):
        self.evidence, self.numbers = {}, {}

    def add(self, ref, kind, value):
        _require(ref not in self.evidence and kind in CLASSES, "DUPLICATE_EVIDENCE")
        self.evidence[ref] = [kind if value is not None else "UNAVAILABLE", value]

    def num(self, ref, kind, value):
        exact = _number(value)
        self.add(ref, kind, exact)
        if exact is not None:
            self.numbers[ref] = exact

def closed_bar_behavior(bars, history):
    """Classify last finalized 4H volume against prior five contiguous bars; not order flow."""
    if history is None or len(history.points) < 6:
        return None
    try:
        by_end = {b.end_ms: b for b in bars}
        points = history.points[-6:]
        selected = [by_end[t] for t, _ in points]
        if any(Decimal(str(b.close)) != close for b, (_, close) in zip(selected, points)):
            return None
        volumes = [Decimal(str(b.volume)) for b in selected]
        if any(not v.is_finite() or v < 0 for v in volumes):
            return None
        baseline = sum(volumes[:-1]) / 5
        if baseline <= 0:
            return None
        last = selected[-1]
        price = "UP" if last.close > last.open else "DOWN" if last.close < last.open else "FLAT"
        activity = "ELEVATED" if volumes[-1] > baseline * Decimal("1.5") else (
            "LOW" if volumes[-1] < baseline * Decimal("0.67") else "NORMAL")
        return (history.cutoff_ms, history.published_ms, price + "_" + activity)
    except (KeyError, ValueError, TypeError, ArithmeticError):
        return None


def _status(row):
    return row.disposition if row.disposition in STATES else "SOURCE_BLOCKED"

def build_bundle(captured, *, scope, snapshot_id, tier, symbol=None, event=None, card=None, context=None,
                 skill_sha256=None):
    """Only allowlisted, prevalidated public projections; no account or journal payload."""
    view = captured.view
    _require(scope in SCOPES and tier in {"ZERO", *TIER_LIMITS}, "SCOPE")
    _require(isinstance(snapshot_id, str) and _SHA.fullmatch(snapshot_id), "SNAPSHOT")
    _require(view.evidence_lane == "GENUINE" and isinstance(view.source_publication_sha256, str)
             and _SHA.fullmatch(view.source_publication_sha256) and type(view.as_of_ms) is int, "PUBLICATION")
    manifest = getattr(captured, "publication_manifest", None)
    expected_symbols = manifest.get("expected_symbols") if type(manifest) is dict else None
    completed_symbols = manifest.get("completed_symbols") if type(manifest) is dict else None
    generation = manifest.get("generation_id") if type(manifest) is dict else None
    _require(type(manifest) is dict and manifest.get("status") == "READY"
             and type(expected_symbols) is list and expected_symbols == completed_symbols
             and set(expected_symbols) == {row.symbol for row in view.rows}
             and all(row.valid_fact for row in view.rows)
             and manifest.get("card_ids") == {row.symbol: row.card_id for row in view.rows}
             and type(generation) is str and _SHA.fullmatch(generation)
             and type(manifest.get("bar_cutoff_venue_ms")) is int
             and manifest.get("source_publication_sha256") == view.source_publication_sha256
             and manifest.get("source_scan_id") == view.source_scan_id
             and manifest.get("source_published_venue_ms") == view.as_of_ms, "PUBLICATION_INCOMPLETE")
    if skill_sha256 is None:
        skill_sha256 = load_skill(Path(__file__).resolve().parents[2] / "hermes_assets/skills/quant-advisory")[1]
    _require(type(skill_sha256) is str and _SHA.fullmatch(skill_sha256), "SKILL_SHA256")
    rows = list(view.rows) if scope == "MARKET" else [r for r in view.rows if r.symbol == symbol]
    _require(bool(rows) and (scope == "MARKET" or len(rows) == 1), "SYMBOL")
    if scope == "MARKET":
        # Aggregate state is a deterministic summary, not a new Core candidate.
        states = {_status(r) for r in rows if r.valid_fact}
        status = next((s for s in ("EXECUTABLE", "WATCH", "NO_SETUP", "INVALID") if s in states), "SOURCE_BLOCKED")
    else:
        status = _status(rows[0])
        _require(snapshot_id == rows[0].card_id, "CARD_BINDING")
    b = _Builder()
    for row in rows:
        p = row.symbol + "."
        c = captured.cards.get(row.symbol)
        if row.valid_fact:
            _require(c is not None and c["card_id"] == row.card_id and card_evidence(c) == "GENUINE", "CARD")
            receipt = c.get("evaluation_receipt") or {}
            _require((receipt.get("source_publication_sha256"), receipt.get("source_scan_id"),
                      receipt.get("bar_cutoff_venue_ms"), receipt.get("source_published_venue_ms")) ==
                     (view.source_publication_sha256, view.source_scan_id,
                      manifest["bar_cutoff_venue_ms"], view.as_of_ms), "MIXED_PUBLICATION")
        b.add(p+"state", "CERTIFIED_DERIVED", _status(row))
        if not row.valid_fact:
            b.add(p+"coverage", "UNAVAILABLE", None)
            continue
        b.add(p+"structure", "CERTIFIED_DERIVED", _code(row.structure_bucket))
        b.add(p+"daily_tone", "CERTIFIED_DERIVED", _code(row.daily_tone))
        b.add(p+"reason", "CERTIFIED_DERIVED", _code(row.dominant_blocker))
        b.add(p+"direction", "CERTIFIED_DERIVED", _code(row.direction))
        for key, kind, raw in (
            ("price", "DIRECT", row.latest_price),
            ("change_4h_pct", "CERTIFIED_DERIVED", row.change_4h_pct),
            ("funding", "DIRECT", row.funding_rate),
            ("oi", "DIRECT", row.oi_base),
            ("oi_delta", "CERTIFIED_DERIVED", row.oi_delta_base),
            ("atr_4h", "CERTIFIED_DERIVED", row.atr_4h),
            ("atr_1h", "CERTIFIED_DERIVED", row.atr_1h),
            ("spread", "PROXY", row.spread_usdt),
        ):
            b.num(p+key, kind, raw)
        b.add(p+"funding_source", "DIRECT", _code(row.funding_provenance))
        b.add(p+"oi_source", "DIRECT", _code(row.oi_provenance))
        b.add(p+"liquidity_source", "PROXY", _code(row.liquidity_source))
        if scope != "MARKET":
            mtf = build_mtf_regime_view(c, market_context=captured.contexts.get(row.symbol), now_ms=view.as_of_ms)
            b.add(p+"alignment", "CERTIFIED_DERIVED", mtf.alignment_state)
            for layer in mtf.layers:
                b.add(p+"mtf."+layer.frame, "CERTIFIED_DERIVED",
                      [layer.bar_state, layer.direction, layer.freshness, layer.background_bias]
                      if layer.bar_state not in {"UNAVAILABLE", "UNKNOWN", "STALE"} else None)
        # Close-only bounded projection: no raw time series or private data.
        hist = captured.history_by_symbol.get(row.symbol)
        if hist and hist.published_ms == view.as_of_ms and hist.cutoff_ms == receipt.get("bar_cutoff_venue_ms"):
            points = hist.points
            if len(points) >= 3:
                last = points[-1][1]
                b.add(p+"recent_close_path", "PROXY",
                      "UP" if last > points[-2][1] > points[-3][1] else
                      "DOWN" if last < points[-2][1] < points[-3][1] else "MIXED")
        if p+"recent_close_path" not in b.evidence:
            b.add(p+"recent_close_path", "UNAVAILABLE", None)
        volume = captured.volume_by_symbol.get(row.symbol)
        b.add(p+"volume_behavior", "PROXY",
              volume[2] if volume and volume[:2] == (receipt.get("bar_cutoff_venue_ms"), view.as_of_ms) else None)
        b.add(p+"true_orderflow", "UNAVAILABLE", None)
    if scope == "MARKET":
        dist = view.structure_distribution
        for key in ("up_symbols", "down_symbols", "range_symbols", "transition_symbols", "unavailable_symbols"):
            b.num("breadth."+key, "CERTIFIED_DERIVED", getattr(dist, key))
    if scope == "CANDIDATE":
        _require(event is not None and card is not None and event.source_card_id == snapshot_id
                 and card["card_id"] == snapshot_id and event.symbol == symbol
                 and event.source_publication_sha256 == view.source_publication_sha256
                 and event.market_status == status, "EVENT_BINDING")
        causal = build_causal_advisory_context(event, card=card, market_context=context)
        for key, value in build_authoritative_numbers(event, card=card, market_context=context).items():
            b.num("candidate."+key, "CERTIFIED_DERIVED", value)
        b.add("candidate.direction", "CERTIFIED_DERIVED", causal["trigger_geometry"]["direction"])
        b.add("candidate.trigger_confirmed", "CERTIFIED_DERIVED", causal["trigger_geometry"]["trigger_confirmed"])
        for key in ("fee_bps", "slippage_bps"):
            b.num("candidate."+key, "CERTIFIED_DERIVED", causal["fees_and_costs"][key])
    for key, value in KNOWLEDGE:
        b.add("knowledge."+key, "KNOWLEDGE", value)
    body = {
        "schema": REQUEST, "snapshot_id": snapshot_id, "scope": scope, "core_status": status, "tier": tier,
        "as_of_ms": view.as_of_ms, "publication": view.source_publication_sha256, "scan": view.source_scan_id,
        "symbols": [r.symbol for r in rows], "evidence": b.evidence, "numeric_dictionary": b.numbers,
        "skill_version": SKILL_VERSION, "skill_sha256": skill_sha256,
        "publication_generation": generation,
        "knowledge_version": KNOWLEDGE_VERSION, "policy_version": POLICY_VERSION,
        "analytical_eligible": status not in {"INVALID", "SOURCE_BLOCKED"},
        "market_execution_eligible": scope != "MARKET" and status == "EXECUTABLE",
        "execution_eligible": False, "event_id": event.event_id if event else None,
    }
    body["visible_limits"] = dict(zip(("summary", "total"), limits(body)))
    body["evidence_digest"] = digest(body)
    body["request_id"] = digest([REQUEST, body["evidence_digest"]])
    body["response"] = {"schema": RESPONSE, **{key: body[key] for key in BINDINGS},
                        **{key: {"text": "中文，不含数值", "refs": ["evidence id"]} if key == "thesis"
                           else [{"text": "中文，不含数值", "refs": ["evidence id"]}] for key in CLAIMS},
                        "numeric_refs": ["numeric_dictionary id"]}
    return EvidenceBundle(encode(body).encode())

def limits(body):
    key = ("STRONG" if body["tier"] == "STRONG" else "MARKET" if body["scope"] == "MARKET" else
           "INSPECTION" if body["scope"] == "INSPECTION" and body["core_status"] != "NO_SETUP" else body["core_status"])
    return LIMITS[key]

def measure_visible_output(payload):
    """Measure model-authored claim text separately from JSON envelope bytes."""
    if type(payload) is not bytes or not payload or len(payload) > 16_384:
        return None
    try:
        result = parse_strict_json(payload)
        if type(result) is not dict:
            return None
        texts = []
        for field in CLAIMS:
            claims = [result.get(field)] if field == "thesis" else result.get(field)
            if type(claims) is not list:
                return None
            for claim in claims:
                if type(claim) is not dict or type(claim.get("text")) is not str:
                    return None
                texts.append(claim["text"])
        visible = "\n".join(texts)
        visible_tokens = estimate_tokens(visible)
        return {
            "visible_output_tokens": visible_tokens,
            "visible_output_chars": sum(len(text) for text in texts),
            "envelope_output_tokens": max(0, estimate_tokens(payload) - visible_tokens),
            "envelope_output_chars": max(0, len(payload.decode("utf-8")) - sum(len(text) for text in texts)),
        }
    except (UnicodeDecodeError, ValueError, TypeError):
        return None


def verify(reply, bundle, *, model, maximum, now_ms):
    body = bundle.body
    _require(body["tier"] in TIER_LIMITS, "ZERO_CALL")
    _require(type(reply) is BackendReply and type(reply.output) is bytes
             and 0 < len(reply.output) <= 16_384 and valid_provider_usage(reply), "REPLY")
    _require(reply.identity_verified is True
             and type(reply.identity_verification_reason) is str and bool(reply.identity_verification_reason)
             and type(reply.execution_provenance) is str and bool(reply.execution_provenance)
             and type(reply.provider_requested) is str and bool(reply.provider_requested)
             and reply.provider_executed == reply.provider_requested
             and reply.model_requested == model and reply.model_executed == model
             and valid_model(reply.model_executed)
             and reply.skill_sha256 == body["skill_sha256"], "PROVIDER_MODEL_UNATTESTED")
    _require(reply.isolation_verified is True, "EXECUTION_ISOLATION_UNVERIFIED")
    if reply.execution_provenance == "FIXTURE":
        _require(reply.identity_verification_reason == "FIXTURE_IDENTITY"
                 and reply.provider_requested == "fixture" and model.startswith("fixture"),
                 "PROVIDER_MODEL_UNATTESTED")
    else:
        _require(reply.execution_provenance == "HERMES_RUNS_EVENTS_AND_STATE_DB_SCHEMA_35"
                 and reply.input_tokens_scope == "HERMES_SESSION"
                 and reply.output_tokens_scope == "HERMES_SESSION"
                 and type(reply.run_id) is str and reply.run_id.startswith("run_")
                 and type(reply.physical_session_id) is str and reply.physical_session_id == reply.run_id
                 and type(reply.events_sha256) is str and _SHA.fullmatch(reply.events_sha256)
                 and reply.tool_call_count == 0 and reply.approval_event_count == 0,
                 "EXECUTION_ISOLATION_UNVERIFIED")
        _require(reply.auxiliary_accounting_status in {
            "FINAL", "PENDING_AT_OBSERVATION", "DERIVED_OR_UNAVAILABLE", "UNAVAILABLE",
        }, "AUXILIARY_ACCOUNTING_STATUS")
    measured = measure_visible_output(reply.output)
    _require(measured is not None, "OUTPUT_JSON")
    _require(reply.visible_output_tokens in (None, measured["visible_output_tokens"])
             and reply.visible_output_chars in (None, measured["visible_output_chars"])
             and reply.envelope_output_tokens in (None, measured["envelope_output_tokens"])
             and reply.envelope_output_chars in (None, measured["envelope_output_chars"]), "OUTPUT_METRICS_MISMATCH")
    _require(measured["visible_output_tokens"] <= maximum, "VISIBLE_TOKEN_LIMIT")
    _require(measured["envelope_output_tokens"] <= JSON_ENVELOPE_LIMITS[body["tier"]],
             "JSON_ENVELOPE_TOKEN_LIMIT")
    result = parse_strict_json(reply.output)
    # Scope is deterministic request metadata, not a model-authored claim.
    # Recover only an omitted scope; mismatched scope or other bindings still fail.
    if type(result) is dict and "scope" not in result:
        result["scope"] = body["scope"]
    _require(type(result) is dict and set(result) == {"schema", *BINDINGS, *CLAIMS, "numeric_refs"}
             and result["schema"] == RESPONSE and all(result[k] == body[k] for k in BINDINGS), "BINDING")
    summary, total = limits(body)
    texts = []
    used = set()
    omitted_refs = set()
    omitted_claims = []
    # MARKET is a read-only interpretation. An unusable optional claim must
    # not hide an otherwise valid review. Core claims and bindings stay strict.
    optional_fields = {"contradictory_evidence", "conditional_scenarios", "watch_conditions"} if body["scope"] == "MARKET" else set()
    for field in CLAIMS:
        claims = [result[field]] if field == "thesis" else result[field]
        _require(type(claims) is list and len(claims) <= 4, "CLAIMS")
        if field in {"supporting_evidence", "limitations", "conditional_scenarios"}:
            _require(bool(claims), "CLAIMS_REQUIRED")
        accepted = []
        for claim in claims:
            _require(type(claim) is dict and set(claim) == {"text", "refs"}, "CLAIM_SCHEMA")
            text, refs = claim["text"], claim["refs"]
            _require(type(text) is str and 0 < len(text) <= (summary if field == "thesis" else total)
                     and text == text.strip() and redact_untrusted_text(text) == text, "TEXT")
            norm = normalize("NFKC", text)
            nonnumeric = re.sub(r"(?i)(?<![A-Za-z0-9])(?:1D|4H|1H|15m|5m)(?![A-Za-z0-9])", "", norm)
            nonnumeric = _strip_cited_evidence_codes(nonnumeric, refs, body["evidence"])
            # Chinese names of configured chart timeframes are labels, not numerical market facts.
            nonnumeric = re.sub(
                r"(?<!持续)(?<!等待)(?<!过去)(?<!未来)(?<!最近)(?<!连续)"
                r"(?:四小时|一小时|十五分钟|五分钟)(?![后前内外之以]|左右|以上|以下|期间)",
                "", nonnumeric)
            safe_text = (not re.search(r"[0-9]", nonnumeric) and not re.search(r"[%％]", norm)
                     and not _NUMERIC_FACT_RE.search(nonnumeric)
                     and not any(regex.search(norm) for regex in (_COMMAND_RE, _OVERRIDE_VETO_RE,
                         _FABRICATED_PROB_RE, _QUALIFICATION_PROMOTION_RE, _SECRET_MARKER))
                     and ((body["core_status"] == "EXECUTABLE" and body["scope"] != "MARKET") or not _positive_status_promotion(norm)))
            _require(type(refs) is list and 1 <= len(refs) <= 5
                     and all(type(r) is str and r in body["evidence"] for r in refs)
                     and len(set(refs)) == len(refs), "EVIDENCE_REF")
            classes = {body["evidence"][r][0] for r in refs}
            if not safe_text and field in optional_fields:
                omitted_claims.append({"field": field, "reason": "UNSAFE_TEXT"})
                omitted_refs.update(refs)
                continue
            _require(safe_text, "UNSAFE_TEXT")
            if field in {"thesis", "supporting_evidence", "contradictory_evidence"}:
                _require(bool(classes & {"DIRECT", "CERTIFIED_DERIVED", "PROXY"}), "NO_OBSERVATION")
            accepted.append(claim)
            used.update(refs)
            texts.append(text)
        if field in optional_fields:
            result[field] = accepted
    refs = result["numeric_refs"]
    _require(type(refs) is list and all(type(r) is str and r in body["numeric_dictionary"] and r in used | omitted_refs for r in refs)
             and len(set(refs)) == len(refs), "NUMERIC_REF")
    refs = [r for r in refs if r in used]
    result["numeric_refs"] = refs
    if omitted_claims:
        result["omitted_claims"] = omitted_claims
    rendered_numbers = [body["numeric_dictionary"][r] for r in refs]
    _require(sum(map(len, texts)) + sum(map(len, rendered_numbers)) <= total, "VISIBLE_LIMIT")
    _require(type(now_ms) is int and now_ms >= body["as_of_ms"], "CLOCK")
    return result | {"verified_ms": now_ms, "model_requested": model,
                     "model_executed": reply.model_executed,
                     "provider_requested": reply.provider_requested,
                     "provider_executed": reply.provider_executed,
                     "physical_session_id": reply.physical_session_id,
                     "execution_provenance": reply.execution_provenance,
                     "identity_verified": reply.identity_verified,
                     "identity_verification_reason": reply.identity_verification_reason,
                     "isolation_verified": reply.isolation_verified,
                     "skill_sha256": reply.skill_sha256,
                     "numbers": {r: body["numeric_dictionary"][r] for r in refs}}

def review_lines(result):
    """Display-only projection; numeric values are inserted by deterministic application."""
    contrary = "；".join(c["text"] for c in result["contradictory_evidence"])
    parts = [label + " · " + "；".join(c["text"] for c in result[key])
             for key, label in (("supporting_evidence", "依据"), ("conditional_scenarios", "情景"),
                                ("watch_conditions", "观察条件"), ("limitations", "局限"))
             if result[key]]
    parts += [r + "=" + v for r, v in result["numbers"].items()]
    if result.get("omitted_claims"):
        parts.append("部分附加情景或观点未通过校验，已省略；当前状态以核心规则为准。")
    return result["thesis"]["text"], contrary, result["verified_ms"], "；".join(parts)

def candidate_compat(result, event, account):
    """Existing V2 renderer adapter. Preserve full V3 result separately in the ledger."""
    contrary = [c["text"] for c in result["contradictory_evidence"]]
    failure = [c["text"] for c in result["conditional_scenarios"]]
    if result["tier"] == "STRONG" and not contrary:
        # Existing V2 renderer requires a critique slot. Label absence, not an invented market contradiction.
        contrary = ["本次未列出独立反证，仍需复核证据局限。"]
    return _make_advisory_v2(
        event, account, tier=result["tier"], delivery_label=DELIVERY_LABEL_VERIFIED,
        model_requested=result["model_requested"], model_executed=result["model_executed"],
        now_ms=result["verified_ms"], grounded_thesis=result["thesis"]["text"],
        contradictory_evidence=contrary, uncertainty_notes=[c["text"] for c in result["limitations"]],
        failure_scenarios=failure, conditional_playbook="；".join(
            c["text"] for k in ("supporting_evidence", "watch_conditions") for c in result[k]),
        referenced_numbers=[NumericReferenceV2(r.removeprefix("candidate."), v)
                            for r, v in result["numbers"].items() if r.startswith("candidate.") and r not in {"candidate.fee_bps", "candidate.slippage_bps"}],
        verification_status="VERIFIED", evidence_refs=_source_references(event),
    ).to_json_object()

def stored_candidate(result):
    return result["candidate_v2"] if result.get("schema") == RESPONSE else result

def load_skill(directory):
    """Return the actual SHA-256 of the loaded SKILL.md bytes for request binding."""
    path = Path(directory)
    skill_bytes = (path / "SKILL.md").read_bytes()
    skill = skill_bytes.decode("utf-8")
    contract = parse_strict_json((path / "references/contract.json").read_bytes())
    _require(contract.get("skill_version") == SKILL_VERSION and contract.get("schema") == RESPONSE,
             "SKILL_VERSION")
    _require(len(skill_bytes) <= 8192, "SKILL_SIZE")
    references = [(p.name, p.read_text(encoding="utf-8")) for p in sorted((path / "references").glob("*.md"))]
    _require(references and any(name == "output-contract.md" for name, _ in references), "SKILL_REFERENCES")
    return skill, sha256(skill_bytes).hexdigest()


@dataclass(frozen=True)
class SummaryPatchKey:
    request_id: str
    original_message_id: str
    receive_id: str
    revision: int
    snapshot_id: str
    payload_digest: str

    def __post_init__(self):
        _require(type(self.revision) is int and self.revision >= 2
                 and all(isinstance(v, str) and _SHA.fullmatch(v)
                         for v in (self.request_id, self.snapshot_id, self.payload_digest))
                 and isinstance(self.original_message_id, str) and self.original_message_id.startswith("om_")
                 and isinstance(self.receive_id, str) and self.receive_id.startswith("oc_"), "PATCH_KEY")


def publication_signature(view, cards=None):
    cards = cards or {}
    return {
        r.symbol: [
            _status(r), r.structure_bucket, r.direction, r.daily_tone,
            (cards.get(r.symbol) or {}).get("episode_id")
            if _status(r) in {"WATCH", "EXECUTABLE"} else None,
        ]
        for r in view.rows if r.valid_fact
    }


def plan_publication_review(current, previous=None, *, previous_signature=None, current_signature=None,
                            last_market_tick=None, allow_periodic=True, allow_material=True):
    """Pure producer-side adapter: one aggregate review per new 4H tick or material change.

    The caller persists its watermark and supplies a system principal. No candle
    fan-out, provider call, queue mutation or synthetic human callback is done here.
    """
    now = current_signature if current_signature is not None else publication_signature(current)
    if not now or current.source_publication_sha256 == getattr(previous, "source_publication_sha256", None):
        return ()
    before = publication_signature(previous) if previous is not None else (previous_signature or {})
    changes = (tuple(sorted(s for s in set(now) | set(before) if now.get(s) != before.get(s)))
               if allow_material else ())
    periodic = (last_market_tick is None if previous is None and previous_signature is None
                else last_market_tick is not None and current.tick_ms > last_market_tick)
    periodic = periodic and allow_periodic
    if not (periodic or changes):
        return ()
    statuses = {facts[0] for facts in now.values()}
    status = next((state for state in ("EXECUTABLE", "WATCH", "NO_SETUP", "INVALID")
                   if state in statuses), "SOURCE_BLOCKED")
    conflict = any((facts[1] == "UP" and facts[3] == "DOWN")
                   or (facts[1] == "DOWN" and facts[3] == "UP") for facts in now.values())
    tier = route(scope="MARKET", status=status, material=bool(changes), periodic=periodic,
                 conflict=conflict)
    return ({
        "scope": "MARKET", "tier": tier, "changed_symbols": changes,
        "tick_ms": current.tick_ms, "publication": current.source_publication_sha256,
        "periodic": periodic, "material": bool(changes), "conflict": conflict,
        "trigger": ("PERIODIC_AND_MATERIAL" if periodic and changes else
                    "PERIODIC" if periodic else "MATERIAL"),
    },) if tier != "ZERO" else ()
