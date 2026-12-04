"""Immutable Card B contract, projections and read-only follow-up."""

import os
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path

from quant_core.model import digest, encode
from quant_transport.http_entity import json_body
from quant_transport.routes import DAILY_USE_SYMBOLS, SYMBOLS

from .context_reader import _is_owner_private_file, _open_state_dir_fd
from .hermes_runs_client import DECLARED_SESSION, IDENTITY, RUN_ID, SHA

SCHEMA = "QUANT_S5_ANALYSIS_CARD_V1"
LEDGER_APP_ID = 0x51533541
LEDGER_VERSION = 2
MAX_BYTES = 32_768
CODE = re.compile(r"[A-Z0-9_:.-]{1,96}")
VOCABULARY = {
    "thesis": ("WATCH_FOR_CONFIRMATION", "REVIEW_ENTRY_ZONE", "REVIEW_MARKET_RISK",
               "MONITOR_REGIME", "INSUFFICIENT_CONTEXT"),
    "risks": ("SIGNAL_MAY_CHANGE", "MARKET_BLOCKER_PRESENT", "PARTIAL_CONTEXT", "NO_CLEAR_OPPORTUNITY"),
    "invalidation": ("RECHECK_CLOSED_BARS", "RECHECK_REGIME", "RECHECK_BLOCKERS", "UNDETERMINED"),
    "missingness": ("NO_ACCOUNT_CONTEXT", "CONTEXT_PARTIAL", "PROVIDER_USAGE_UNKNOWN", "UNDETERMINED"),
}
OBSERVED_KEYS = {"symbol", "card_id", "card_sha", "episode_id", "market_state", "as_of_ms", "cutoff_ms",
                 "publication_sha", "context_sha", "source_sha", "context_status", "blockers", "missing_features"}
EVENT_CODES = frozenset({"NEW_WATCH", "FIRST_EXECUTABLE", "INVALIDATION", "BLOCKER_CHANGE",
                         "ENTRY_ZONE_CHANGE", "REGIME_CHANGE", "FOUR_HOUR_SUMMARY"})
STATES = frozenset({"WATCH", "EXECUTABLE", "NO_SETUP", "INVALID"})
NORMALIZED_COUNTERS = frozenset({"input_tokens", "output_tokens", "total_tokens", "cache_read_tokens",
                                 "cache_write_tokens"})
UNKNOWN_FIELDS = frozenset({"raw_usage", "reasoning_tokens", "physical_attempt_ids", "main_requests",
                             "retry_requests", "auxiliary_requests", "cache_billing_benefit", "native_profile"})


class AnalysisCardError(ValueError):
    pass


def _sha(value):
    return isinstance(value, str) and SHA.fullmatch(value) is not None


def _identifier(value):
    return value is None or isinstance(value, str) and bool(IDENTITY.fullmatch(value))


def _positive(value):
    return type(value) is int and 0 < value < 2**63


def _codes(values):
    return (type(values) is list and len(values) <= 24
            and all(isinstance(value, str) and CODE.fullmatch(value) for value in values))


SUPPORTED_ANALYSIS_SYMBOLS = frozenset(DAILY_USE_SYMBOLS)
MAX_OBSERVED_SYMBOLS = len(DAILY_USE_SYMBOLS)


def _observed(row):
    if (
        type(row) is not dict or set(row) != OBSERVED_KEYS or row["symbol"] not in SUPPORTED_ANALYSIS_SYMBOLS
        or row["market_state"] not in STATES or not all(_sha(row[key]) for key in ("card_id", "card_sha", "publication_sha"))
        or any(row[key] is not None and not _sha(row[key]) for key in ("context_sha", "source_sha", "episode_id"))
        or not _positive(row["cutoff_ms"]) or not _positive(row["as_of_ms"]) or row["cutoff_ms"] > row["as_of_ms"]
        or not isinstance(row["context_status"], str) or not CODE.fullmatch(row["context_status"])
        or not _codes(row["blockers"]) or not _codes(row["missing_features"])
    ):
        raise AnalysisCardError("ANALYSIS_OBSERVATION_INVALID")
    return row


def observation(plan):
    """Use only the causal, bounded projection produced by the QUANT queue."""
    facts = [
        _observed({
            "symbol": fact["symbol"], "card_id": fact["card_id"], "card_sha": fact["card_sha"],
            "episode_id": fact["episode_id"],
            "market_state": fact["state"], "as_of_ms": fact["as_of_ms"], "cutoff_ms": fact["cutoff_ms"],
            "publication_sha": fact["publication_sha"], "context_sha": fact["context_sha"],
            "source_sha": fact["source_sha"], "context_status": fact["context_status"],
            "blockers": fact["blockers"], "missing_features": sorted(name.upper() for name in fact["missing_features"]),
        })
        for fact in plan["facts"]
    ]
    events = [{"id": event["id"], "code": event["code"], "symbol": event.get("symbol")} for event in plan["events"]]
    return _validate_observation({"facts": facts, "events": events, "missing_symbols": plan["missing_symbols"]})


def _validate_observation(value):
    if type(value) is not dict or set(value) != {"facts", "events", "missing_symbols"}:
        raise AnalysisCardError("ANALYSIS_OBSERVATION_INVALID")
    facts, events, missing = (value[key] for key in ("facts", "events", "missing_symbols"))
    if (type(facts) is not list or not 1 <= len(facts) <= MAX_OBSERVED_SYMBOLS
            or type(events) is not list or not 1 <= len(events) <= 24):
        raise AnalysisCardError("ANALYSIS_BATCH_LIMIT")
    symbols = {_observed(fact)["symbol"] for fact in facts}
    if len(symbols) != len(facts) or len({fact["card_id"] for fact in facts}) != len(facts):
        raise AnalysisCardError("ANALYSIS_DUPLICATE_CARD")
    ids = set()
    states = {fact["symbol"]: fact["market_state"] for fact in facts}
    required_state = {"NEW_WATCH": "WATCH", "FIRST_EXECUTABLE": "EXECUTABLE", "INVALIDATION": "INVALID"}
    for event in events:
        if (type(event) is not dict or set(event) != {"id", "code", "symbol"} or not _sha(event["id"])
                or event["id"] in ids or event["code"] not in EVENT_CODES
                or (event["symbol"] is not None if event["code"] == "FOUR_HOUR_SUMMARY" else event["symbol"] not in symbols)):
            raise AnalysisCardError("ANALYSIS_EVENT_INVALID")
        if event["code"] in required_state and states[event["symbol"]] != required_state[event["code"]]:
            raise AnalysisCardError("ANALYSIS_EVENT_FACT_CONFLICT")
        ids.add(event["id"])
    if (type(missing) is not list or len(missing) > MAX_OBSERVED_SYMBOLS
            or len(missing) != len(set(missing))
            or len(symbols) + len(missing) > MAX_OBSERVED_SYMBOLS
            or any(item not in SUPPORTED_ANALYSIS_SYMBOLS - symbols for item in missing)):
        raise AnalysisCardError("ANALYSIS_MISSING_SYMBOL_INVALID")
    return value


def parse_interpretation(raw):
    if not isinstance(raw, str) or not 1 <= len(raw.encode()) <= 4096:
        raise AnalysisCardError("ANALYSIS_OUTPUT_SIZE")
    return _interpretation(json_body(raw.encode()))


def _interpretation(value):
    if type(value) is not dict or set(value) != set(VOCABULARY):
        raise AnalysisCardError("ANALYSIS_OUTPUT_SCHEMA")
    for section, allowed in VOCABULARY.items():
        choices = value[section]
        if (type(choices) is not list or not 1 <= len(choices) <= len(allowed)
                or any(type(choice) is not str or choice not in allowed for choice in choices)
                or len(set(choices)) != len(choices)):
            raise AnalysisCardError("ANALYSIS_OUTPUT_ENUM")
    return value


def _validate_telemetry(value):
    identities = {"physical_session_id", "provider", "model", "route_source"}
    known = {"declared_session_key", "usage_provenance", "normalized", "latency_ms"} | identities | UNKNOWN_FIELDS
    if (type(value) is not dict or set(value) != known or value["declared_session_key"] != DECLARED_SESSION
            or value["usage_provenance"] not in {"HERMES_NORMALIZED_SESSION_COUNTERS", "UNKNOWN"}
            or not all(_identifier(value[key]) for key in identities)
            or any(value[field] is not None for field in UNKNOWN_FIELDS)
            or value["latency_ms"] is not None and not _positive(value["latency_ms"])):
        raise AnalysisCardError("ANALYSIS_USAGE_INVALID")
    counters = value["normalized"]
    if (type(counters) is not dict or set(counters) != NORMALIZED_COUNTERS or any(
        number is not None and (type(number) is not int or not 0 <= number < 2**63) for number in counters.values()
    )):
        raise AnalysisCardError("ANALYSIS_USAGE_INVALID")


def make_artifact(*, observation_data, interpretation, telemetry, release_sha, request_sha,
                  run_id, tick, created_ms, expires_ms):
    artifact = {
        "schema": SCHEMA, "release_sha": release_sha, "request_sha": request_sha, "native_run_id": run_id,
        "tick_ms": tick, "created_ms": created_ms, "expires_ms": expires_ms,
        "observation": observation_data, "interpretation": interpretation, "telemetry": telemetry,
        "account": "UNAVAILABLE", "trade_execution": "DISABLED",
    }
    artifact["analysis_id"] = _analysis_id(artifact)
    return validate_artifact(artifact)


def _analysis_id(artifact):
    return digest([SCHEMA, artifact["release_sha"], artifact["request_sha"], artifact["native_run_id"],
                   artifact["tick_ms"], digest(artifact["observation"])])


def validate_artifact(artifact):
    keys = {"schema", "analysis_id", "release_sha", "request_sha", "native_run_id", "tick_ms",
            "created_ms", "expires_ms", "observation", "interpretation", "telemetry", "account", "trade_execution"}
    if (
        type(artifact) is not dict or set(artifact) != keys or artifact["schema"] != SCHEMA
        or any(not _sha(artifact[key]) for key in ("analysis_id", "release_sha", "request_sha"))
        or not isinstance(artifact["native_run_id"], str) or not RUN_ID.fullmatch(artifact["native_run_id"])
        or any(not _positive(artifact[key]) for key in ("tick_ms", "created_ms", "expires_ms"))
        or artifact["account"] != "UNAVAILABLE" or artifact["trade_execution"] != "DISABLED"
    ):
        raise AnalysisCardError("ANALYSIS_ARTIFACT_INVALID")
    observed = _validate_observation(artifact["observation"])
    _interpretation(artifact["interpretation"])
    _validate_telemetry(artifact["telemetry"])
    as_of = [row["as_of_ms"] for row in observed["facts"]]
    if (artifact["analysis_id"] != _analysis_id(artifact) or not artifact["tick_ms"] <= min(as_of) <= max(as_of)
            <= artifact["created_ms"] or not max(as_of) < artifact["expires_ms"] <= min(as_of) + 240_000
            or len(encode(artifact).encode()) > MAX_BYTES):
        raise AnalysisCardError("ANALYSIS_ARTIFACT_BINDING")
    return artifact


def freshness(artifact, now_ms):
    if now_ms < artifact["created_ms"]:
        return "CLOCK_UNVERIFIED"
    return "FRESH" if now_ms < artifact["expires_ms"] else "STALE_AUDIT_ONLY"


_UTC8 = timezone(timedelta(hours=8))
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_STATE_ZH = {
    "EXECUTABLE": "行情侧合格候选",
    "WATCH": "重点观察",
    "NO_SETUP": "无入场形态",
    "INVALID": "信号已失效",
}
_EVENT_ZH = {
    "NEW_WATCH": "新观察候选",
    "FIRST_EXECUTABLE": "首次行情侧合格",
    "INVALIDATION": "信号失效",
    "BLOCKER_CHANGE": "阻断项变更",
    "ENTRY_ZONE_CHANGE": "入场区间变更",
    "REGIME_CHANGE": "4H状态变更",
    "FOUR_HOUR_SUMMARY": "4小时汇总",
}
_SECTION_ZH = {
    "thesis": "核心判断",
    "risks": "风险提示",
    "invalidation": "复核与失效",
    "missingness": "缺失与未知",
}
_ENUM_ZH = {
    "WATCH_FOR_CONFIRMATION": "等待收盘确认",
    "REVIEW_ENTRY_ZONE": "复核入场区间",
    "REVIEW_MARKET_RISK": "复核行情风险",
    "MONITOR_REGIME": "跟踪多周期状态",
    "INSUFFICIENT_CONTEXT": "上下文证据不足",
    "SIGNAL_MAY_CHANGE": "信号可能随后续K线变化",
    "MARKET_BLOCKER_PRESENT": "存在行情侧阻断条件",
    "PARTIAL_CONTEXT": "侧车上下文仅部分可用",
    "NO_CLEAR_OPPORTUNITY": "当前无明确入场机会",
    "RECHECK_CLOSED_BARS": "需复核最新收盘K线",
    "RECHECK_REGIME": "需复核4H/1D周期状态",
    "RECHECK_BLOCKERS": "需复核Core阻断原因",
    "UNDETERMINED": "未确定",
    "NO_ACCOUNT_CONTEXT": "账户上下文未接入",
    "CONTEXT_PARTIAL": "侧车上下文部分缺失",
    "PROVIDER_USAGE_UNKNOWN": "模型用量信息未知",
}


def _utc8(value):
    if not _positive(value):
        return "UNAVAILABLE"
    try:
        stamp = (_EPOCH + timedelta(milliseconds=value)).astimezone(_UTC8)
    except OverflowError:
        return "UNAVAILABLE"
    return stamp.isoformat(sep=" ", timespec="milliseconds")


def render_analysis(artifact):
    """Use plain-text Feishu elements. Interpretations can contain only enum labels."""
    validate_artifact(artifact)
    obs = artifact["observation"]
    event_parts = [
        f"{event['symbol'] + ' ' if event['symbol'] else ''}{_EVENT_ZH[event['code']]}（{event['code']}）"
        for event in obs["events"]
    ]
    fact_lines = [f"触发事件：{'；'.join(event_parts)}"]
    for fact in obs["facts"]:
        state = fact["market_state"]
        fact_lines.append(
            f"{fact['symbol']} · {_STATE_ZH[state]}（{state}）· 行情截至 {_utc8(fact['as_of_ms'])}（UTC+8）"
        )
        fact_lines.append(f"绑定 Card A：{fact['card_id']}")
        details = [f"上下文：{fact['context_status']}"]
        if fact["blockers"]:
            details.append(f"阻断：{'、'.join(fact['blockers'])}")
        if fact["missing_features"]:
            details.append(f"缺失：{'、'.join(fact['missing_features'])}")
        fact_lines.append(" · ".join(details))
    if missing := obs["missing_symbols"]:
        fact_lines.append(f"缺失标的：{'、'.join(missing)}")

    interp_lines = [
        f"{_SECTION_ZH[key]}：{'；'.join(f'{_ENUM_ZH[item]}（{item}）' for item in artifact['interpretation'][key])}"
        for key in ("thesis", "risks", "invalidation", "missingness")
    ]
    footer_lines = [
        f"解读ID：{artifact['analysis_id']}",
        (
            f"生成：{_utc8(artifact['created_ms'])} · 过期上限：{_utc8(artifact['expires_ms'])}（UTC+8） · "
            "当前新鲜度：UNKNOWN（过期后仅作审计 STALE_AUDIT_ONLY）"
        ),
        "账户：UNAVAILABLE · TRADE DISABLED · 零自动下单 · 辅助解读不改变 Card A 判定",
        "复核：可 @Azrael 附上方完整 Card A ID 查询历史解读（quant_query analysis）",
    ]
    return {
        "header": {
            "template": "indigo",
            "title": {"tag": "plain_text", "content": "QUANT · Analysis · 辅助解读（Card B）"},
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": "**确定性事实（不可变 Card A 观测）**"}},
            {"tag": "div", "text": {"tag": "plain_text", "content": "\n".join(fact_lines)}},
            {"tag": "hr"},
            {"tag": "div", "text": {"tag": "lark_md", "content": "**辅助解读（受控枚举 · 不改变 Card A）**"}},
            {"tag": "div", "text": {"tag": "plain_text", "content": "\n".join(interp_lines)}},
            {"tag": "note", "elements": [{"tag": "plain_text", "content": "\n".join(footer_lines)}]},
        ],
    }


def _read(root, query, params):
    """Read owner-private installed schema without creating a database or sidecar."""
    path = Path(root) / "analysis.sqlite"
    try:
        parent = _open_state_dir_fd(root)
    except FileNotFoundError:
        return []
    try:
        info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        if not _is_owner_private_file(info):
            raise AnalysisCardError("ANALYSIS_READER_PERMISSIONS")
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            if db.execute("PRAGMA application_id").fetchone()[0] != LEDGER_APP_ID:
                raise AnalysisCardError("ANALYSIS_LEDGER_IDENTITY")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version in {0, 1}:
                return []
            if version != LEDGER_VERSION:
                raise AnalysisCardError("ANALYSIS_LEDGER_VERSION")
            rows = db.execute(query, params).fetchall()
    except FileNotFoundError:
        return []
    finally:
        os.close(parent)
    result = []
    for payload, pin, destination, analysis_id in rows:
        if len(payload.encode()) > MAX_BYTES or sha256(payload.encode()).hexdigest() != pin:
            raise AnalysisCardError("ANALYSIS_ARTIFACT_DIGEST")
        artifact = validate_artifact(json_body(payload.encode()))
        if artifact["analysis_id"] != analysis_id:
            raise AnalysisCardError("ANALYSIS_ARTIFACT_BINDING")
        result.append((artifact, destination))
    return result


def read_analysis(root, analysis_id):
    if not _sha(analysis_id):
        raise AnalysisCardError("ANALYSIS_ID_INVALID")
    records = _read(root, "SELECT payload,payload_sha,destination,id FROM analysis_artifacts WHERE id=?", (analysis_id,))
    return records[0] if records else None


def analysis_history(root, card_id, *, limit, before_ms, now_ms):
    if not _sha(card_id) or type(limit) is not int or not 1 <= limit <= 10 or not _positive(before_ms):
        raise AnalysisCardError("ANALYSIS_HISTORY_SELECTOR")
    records = _read(
        root, "SELECT a.payload,a.payload_sha,a.destination,a.id FROM analysis_artifacts a "
        "JOIN analysis_card_refs r ON a.id=r.analysis_id WHERE r.card_id=? AND a.created_ms<? "
        "ORDER BY a.created_ms DESC,a.id DESC LIMIT ?", (card_id, before_ms, limit),
    )
    for artifact, _ in records:
        if card_id not in {row["card_id"] for row in artifact["observation"]["facts"]}:
            raise AnalysisCardError("ANALYSIS_ARTIFACT_BINDING")
    return [{"artifact": artifact, "freshness": freshness(artifact, now_ms)} for artifact, _ in records]
