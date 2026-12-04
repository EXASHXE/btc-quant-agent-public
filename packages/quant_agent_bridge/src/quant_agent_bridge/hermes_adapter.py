"""Typed, paired-sender boundary for native Hermes tools."""

from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass, is_dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from stat import S_IMODE, S_ISREG
from time import monotonic, sleep
from typing import Any

from quant_core.journal import MANUAL_ACTIONS
from quant_core.model import digest
from quant_core.review_storage import review_db

from .facade import AgentFacade, BridgeError, positive_timestamp, sha256_text

from .hermes_runs_client import HermesRunsClient, RunsError, make_advisory_request, normalized_telemetry


def native_advisory_backend(credentials_directory, provider):
    """Adapt the one native Runs host to the public-only EventAdvisoryV2 lane."""
    from .event_advisory import BackendReply, NativeHermesAdvisoryBackend

    client = HermesRunsClient(credentials_directory) if credentials_directory is not None else None

    def invoke(prompt, *, model_requested, max_input_tokens, max_output_tokens, timeout_ms):
        if client is None or len(prompt) > max_input_tokens:
            raise RunsError("ADVISORY_NATIVE_HOST_UNAVAILABLE")
        deadline = monotonic() + timeout_ms / 1000
        run_deadline = deadline - min(0.25, timeout_ms / 4000)
        request = make_advisory_request(prompt, provider=provider, model=model_requested)
        run_id = client.start(request, deadline=run_deadline)
        terminal = False
        try:
            while monotonic() < run_deadline:
                status = client.status(run_id, deadline=run_deadline)
                state = status["status"]
                terminal = state in ("completed", "failed", "cancelled", "interrupted")
                if state == "completed":
                    telemetry = normalized_telemetry(status)
                    output = status.get("output")
                    if (type(output) is not str or telemetry["provider"] not in (None, provider)
                            or telemetry["model"] not in (None, model_requested)):
                        raise RunsError("ADVISORY_NATIVE_OUTPUT_UNCONFIRMED")
                    counters = telemetry["normalized"]
                    return BackendReply(output.encode("utf-8"), telemetry["model"],
                                        counters["input_tokens"], counters["output_tokens"])
                if terminal or state not in ("queued", "running"):
                    raise RunsError("ADVISORY_NATIVE_RUN_FAILED")
                sleep(max(0, min(0.05, run_deadline - monotonic())))
            raise TimeoutError("ADVISORY_NATIVE_DEADLINE")
        except RunsError:
            if monotonic() >= run_deadline:
                raise TimeoutError("ADVISORY_NATIVE_DEADLINE") from None
            raise
        finally:
            if not terminal and monotonic() < deadline:
                with suppress(RunsError):
                    client.stop(run_id, deadline=deadline)

    return NativeHermesAdvisoryBackend(invoke, public_only=True)


HOME_CHAT = "oc_76abb4b61114d408b94248bd4d9e646a"
OPEN_ID = re.compile(r"ou_[A-Za-z0-9_-]{1,64}")
MESSAGE_ID = re.compile(r"om_[A-Za-z0-9_-]{1,100}")
POLICY_MAX_BYTES = 128 * 1024
FEEDBACK_FIELDS = {"sender_open_id", "chat_id", "card_id", "action", "time_ms", "note"}


@dataclass(frozen=True, slots=True)
class FeishuOrigin:
    """Constructed by the trusted gateway integration, independently of tool arguments."""

    sender_open_id: str
    chat_id: str
    message_id: str
    time_ms: int


def paired_senders(path: Path) -> set[str]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not S_ISREG(info.st_mode) or S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.geteuid():
                raise BridgeError("HERMES_POLICY_UNAVAILABLE")
            data = stream.read(POLICY_MAX_BYTES + 1)
        if len(data) > POLICY_MAX_BYTES:
            raise BridgeError("HERMES_POLICY_UNAVAILABLE")
        records = json.loads(data)
    except (OSError, UnicodeError, ValueError) as exc:
        raise BridgeError("HERMES_POLICY_UNAVAILABLE") from exc
    if not isinstance(records, dict) or any(not isinstance(record, dict) for record in records.values()):
        raise BridgeError("HERMES_POLICY_UNAVAILABLE")
    return {sender for sender in records if OPEN_ID.fullmatch(sender)}


def authorize(origin: FeishuOrigin, policy: Path) -> None:
    if (not isinstance(origin, FeishuOrigin) or origin.chat_id != HOME_CHAT
            or not isinstance(origin.sender_open_id, str) or not OPEN_ID.fullmatch(origin.sender_open_id)
            or not isinstance(origin.message_id, str) or not MESSAGE_ID.fullmatch(origin.message_id)
            or not positive_timestamp(origin.time_ms)):
        raise BridgeError("HERMES_ORIGIN_UNAUTHORIZED")
    if origin.sender_open_id not in paired_senders(policy):
        raise BridgeError("HERMES_SENDER_UNAUTHORIZED")


def record_feedback(facade: AgentFacade, origin: FeishuOrigin, payload: dict, policy: Path) -> dict:
    authorize(origin, policy)
    if not isinstance(payload, dict) or set(payload) != FEEDBACK_FIELDS:
        raise BridgeError("HERMES_FEEDBACK_INVALID")
    if (payload["sender_open_id"] != origin.sender_open_id or payload["chat_id"] != origin.chat_id
            or not positive_timestamp(payload["time_ms"]) or payload["time_ms"] != origin.time_ms):
        raise BridgeError("HERMES_ORIGIN_MISMATCH")
    if not sha256_text(payload["card_id"]):
        raise BridgeError("HERMES_FULL_CARD_ID_REQUIRED")
    if (not isinstance(payload["action"], str) or payload["action"] not in MANUAL_ACTIONS
            or not isinstance(payload["note"], str) or len(payload["note"]) > 2000):
        raise BridgeError("HERMES_FEEDBACK_INVALID")

    # Identify the person and the feedback event separately. The frozen journal deduplicates
    # by event identity, so two comments from the same verified sender can both be recorded.
    message_digest = sha256(origin.message_id.encode("ascii")).hexdigest()[:48]
    event = facade.record_manual_feedback(
        payload["card_id"], origin.sender_open_id, payload["action"], origin.time_ms, payload["note"],
        operator_event_id=f"{origin.sender_open_id}:{message_digest}",
    )
    return {**event, "card_id": payload["card_id"]}


# ---------------------------------------------------------------------------
# TRADE-01C: Native Hermes NL Trade Drafting, Status & Reconciled Fill Linkage
# ---------------------------------------------------------------------------

TRADE_DRAFT_DB = "trade_drafts.sqlite"
_TRADE_DRAFT_APP_ID = 0x51544452
_TRADE_DRAFT_SCHEMA = (
    """CREATE TABLE trade_drafts (
        intent_id TEXT NOT NULL,
        revision INTEGER NOT NULL,
        owner_principal TEXT NOT NULL,
        symbol TEXT NOT NULL,
        action TEXT NOT NULL,
        side TEXT NOT NULL,
        state TEXT NOT NULL,
        trade_mode TEXT NOT NULL,
        plan_sha256 TEXT NOT NULL,
        created_at_ms INTEGER NOT NULL,
        intent_json TEXT NOT NULL,
        order_plan_json TEXT NOT NULL,
        PRIMARY KEY (intent_id, revision)
    ) WITHOUT ROWID""",
    "CREATE INDEX trade_drafts_symbol_time ON trade_drafts(symbol, created_at_ms DESC)",
)

TRADE_DRAFT_TOOL_NAME = "quant_trade_draft"
TRADE_STATUS_TOOL_NAME = "quant_trade_status"
NL_MAX_CHARS = 2000
DRAFT_DEFAULT_TTL_MS = 15 * 60 * 1000
RECONCILED_FILL_STATES = frozenset({"PARTIALLY_FILLED", "FILLED"})
OFFLINE_FALLBACK_SUPPORTED_ACTIONS = frozenset({"OPEN_POSITION", "ADD_POSITION"})
_PROTECTIVE_ORDER_TYPES = frozenset({
    "TAKE_PROFIT",
    "TAKE_PROFIT_MARKET",
    "STOP",
    "STOP_MARKET",
    "TRAILING_STOP_MARKET",
})
_COID_TP_RE = re.compile(r"(?:^|[_-])tp(?:[_-]?\d+)?(?:$|[_-])", re.IGNORECASE)
_COID_SL_RE = re.compile(r"(?:^|[_-])sl(?:[_-]?\d+)?(?:$|[_-])", re.IGNORECASE)

_NL_SYMBOL_RE = re.compile(r"\b([A-Z0-9]{2,15}USDT)\b", re.IGNORECASE)
_NL_SHORT_SYMBOL_RE = re.compile(r"\b(BTC|ETH|SOL|BNB|XRP|DOGE|ADA|AVAX|LINK)\b", re.IGNORECASE)
_NL_QTY_RE = re.compile(
    r"(?:(?:qty|quantity|size|amount|数量|仓位)\s*[:=]?\s*([0-9]+(?:\.[0-9]+)?))"
    r"|(?:([0-9]+(?:\.[0-9]+)?)\s*(?:BTCUSDT|ETHUSDT|SOLUSDT|BTC|ETH|SOL)\b)",
    re.IGNORECASE,
)
_NL_PRICE_RE = re.compile(
    r"(?:(?:@|at|price|entry|limit|限价|价格|入场价?)\s*[:=]?\s*([0-9]+(?:\.[0-9]+)?))",
    re.IGNORECASE,
)
_NL_SL_RE = re.compile(
    r"(?:(?:sl|stop_loss|stop\s*loss|stop|止损价?)\s*[:=@]?\s*([0-9]+(?:\.[0-9]+)?))",
    re.IGNORECASE,
)
_NL_TP_BLOCK_RE = re.compile(
    r"(?:(?:tp\d*|take_profit|take\s*profit|止盈价?)\s*[:=@]?\s*"
    r"([0-9]+(?:\.[0-9]+)?(?:\s*[,/，、]\s*[0-9]+(?:\.[0-9]+)?)*))",
    re.IGNORECASE,
)
_SECRET_LIKE_RE = re.compile(
    r"(?:api[_-]?key|api[_-]?secret|bearer\s+[a-z0-9._-]+|sk-[a-z0-9]{16,}|ghp_[a-z0-9]{20,})",
    re.IGNORECASE,
)
_SAFE_TAG_RE = re.compile(r"[^A-Za-z0-9_:-]+")
_TRADE_DRAFT_REQUEST_KEYS = frozenset({
    "nl_text",
    "text",
    "source",
    "episode_id",
    "symbol",
    "action",
    "side",
    "order_type",
    "quantity",
    "price",
    "tp_targets",
    "sl_price",
    "account_scope",
    "revision",
    "intent_id",
    "account_mode",
    "position_mode",
    "reference_price",
    "risk_unit_usdt",
})
_TRADE_STATUS_REQUEST_KEYS = frozenset({"intent_id", "symbol", "limit"})
_MAKER_FEE_RATE = Decimal("0.0002")
_TAKER_FEE_RATE = Decimal("0.0005")


def _parse_positive_decimal(value: Any, *, field_error: str = "TRADE_DRAFT_INVALID") -> Decimal:
    if value is None or type(value) is bool:
        raise BridgeError(field_error)
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise BridgeError(field_error) from exc
    if not dec.is_finite() or dec <= 0:
        raise BridgeError(field_error)
    return dec


def _format_decimal(value: Decimal) -> str:
    text = format(value.normalize(), "f")
    return text[:-2] if text.endswith(".0") else text


def _normalize_tp_targets(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, (str, int, Decimal)):
        return (_format_decimal(_parse_positive_decimal(raw)),)
    if not isinstance(raw, Sequence) or isinstance(raw, (bytes, bytearray)):
        raise BridgeError("TRADE_DRAFT_INVALID")
    if len(raw) > 5:
        raise BridgeError("TRADE_DRAFT_INVALID")
    out: list[str] = []
    for item in raw:
        if isinstance(item, Mapping):
            out.append(_format_decimal(_parse_positive_decimal(item.get("price"))))
        else:
            out.append(_format_decimal(_parse_positive_decimal(item)))
    return tuple(out)


def parse_nl_trade_request(
    nl_text: str | None = None,
    *,
    overrides: Mapping[str, Any] | None = None,
    default_account_scope: str = "DEFAULT_OFFLINE",
) -> dict[str, Any]:
    """Parse a human NL trade request and/or structured fields into normalized draft inputs.

    Fail-closed on ambiguous/missing required fields or secret-like text.
    Never submits or triggers any order.
    """
    from .trade_cards import TRADE_INTENT_SOURCES, TradeAction

    parsed: dict[str, Any] = {}
    if nl_text is not None:
        if type(nl_text) is not str or not nl_text.strip() or len(nl_text) > NL_MAX_CHARS:
            raise BridgeError("TRADE_DRAFT_INVALID")
        if "\x00" in nl_text or _SECRET_LIKE_RE.search(nl_text):
            raise BridgeError("TRADE_DRAFT_INVALID")
        text = nl_text.strip()
        lower = text.lower()

        # Extract symbol (full *USDT first, then major shorthand)
        sym_match = _NL_SYMBOL_RE.search(text)
        if sym_match:
            parsed["symbol"] = sym_match.group(1).upper()
        else:
            short_match = _NL_SHORT_SYMBOL_RE.search(text)
            if short_match:
                parsed["symbol"] = short_match.group(1).upper() + "USDT"

        # Extract action
        if any(tok in lower for tok in ("replace tp", "replace_tp_sl", "替换止盈止损", "修改止盈止损")):
            parsed["action"] = TradeAction.REPLACE_TP_SL.value
        elif any(tok in lower for tok in ("set tp", "set_tp_sl", "update tp", "设置止盈止损", "调整止盈止损")):
            parsed["action"] = TradeAction.SET_TP_SL.value
        elif any(tok in lower for tok in ("cancel", "撤单", "撤销")):
            parsed["action"] = TradeAction.CANCEL_ORDER.value
        elif any(tok in lower for tok in ("amend", "改单", "修改委托")):
            parsed["action"] = TradeAction.AMEND_ORDER.value
        elif any(tok in lower for tok in ("close", "平仓", "全平")):
            parsed["action"] = TradeAction.CLOSE_POSITION.value
        elif any(tok in lower for tok in ("reduce", "减仓")):
            parsed["action"] = TradeAction.REDUCE_POSITION.value
        elif any(tok in lower for tok in ("add", "加仓")):
            parsed["action"] = TradeAction.ADD_POSITION.value
        elif any(tok in lower for tok in ("open", "开仓", "开多", "开空", "buy", "sell", "long", "short", "做多", "做空", "买入", "卖出")):
            parsed["action"] = TradeAction.OPEN_POSITION.value

        # Extract side
        has_buy = any(tok in lower for tok in ("buy", "long", "开多", "做多", "买入")) or bool(
            re.search(r"(?:^|\s)多(?:\s|$|[0-9])", text)
        )
        has_sell = any(tok in lower for tok in ("sell", "short", "开空", "做空", "卖出")) or bool(
            re.search(r"(?:^|\s)空(?:\s|$|[0-9])", text)
        )
        if has_buy and has_sell:
            raise BridgeError("TRADE_DRAFT_AMBIGUOUS")
        if has_buy:
            parsed["side"] = "BUY"
        elif has_sell:
            parsed["side"] = "SELL"

        # Extract quantity
        qty_match = _NL_QTY_RE.search(text)
        if qty_match:
            qty_raw = qty_match.group(1) or qty_match.group(2)
            parsed["quantity"] = _format_decimal(_parse_positive_decimal(qty_raw))

        # Extract entry price
        price_match = _NL_PRICE_RE.search(text)
        if price_match:
            parsed["price"] = _format_decimal(_parse_positive_decimal(price_match.group(1)))

        # Extract order_type
        if any(tok in lower for tok in ("market", "市价")):
            parsed["order_type"] = "MARKET"
        elif any(tok in lower for tok in ("limit", "限价")) or "price" in parsed:
            parsed["order_type"] = "LIMIT"

        # Extract SL price
        sl_match = _NL_SL_RE.search(text)
        if sl_match:
            parsed["sl_price"] = _format_decimal(_parse_positive_decimal(sl_match.group(1)))

        # Extract TP targets (supports multiple targets e.g. "tp 68000, 70000" or "tp1 68000 tp2 70000")
        tp_values: list[str] = []
        for tp_match in _NL_TP_BLOCK_RE.finditer(text):
            for chunk in re.split(r"[,/，、\s]+", tp_match.group(1).strip()):
                if chunk:
                    tp_values.append(_format_decimal(_parse_positive_decimal(chunk)))
        if tp_values:
            parsed["tp_targets"] = tuple(tp_values)

    merged = dict(parsed)
    if overrides:
        for key, value in overrides.items():
            if value is not None:
                merged[key] = value

    symbol = merged.get("symbol")
    if not isinstance(symbol, str):
        raise BridgeError("TRADE_DRAFT_INVALID")
    symbol = symbol.strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{2,15}USDT", symbol):
        raise BridgeError("TRADE_DRAFT_INVALID")

    action = str(merged.get("action") or TradeAction.OPEN_POSITION.value).strip().upper()
    if action not in {a.value for a in TradeAction}:
        raise BridgeError("TRADE_DRAFT_INVALID")

    side = merged.get("side")
    if not isinstance(side, str) or side.strip().upper() not in {"BUY", "SELL"}:
        raise BridgeError("TRADE_DRAFT_INVALID")
    side = side.strip().upper()

    quantity = _format_decimal(_parse_positive_decimal(merged.get("quantity")))

    price_raw = merged.get("price")
    price = _format_decimal(_parse_positive_decimal(price_raw)) if price_raw is not None else None

    order_type_raw = merged.get("order_type")
    if order_type_raw is None:
        order_type = "LIMIT" if price is not None else "MARKET"
    elif isinstance(order_type_raw, str) and order_type_raw.strip().upper() in {"LIMIT", "MARKET"}:
        order_type = order_type_raw.strip().upper()
    else:
        raise BridgeError("TRADE_DRAFT_INVALID")

    sl_raw = merged.get("sl_price")
    sl_price = _format_decimal(_parse_positive_decimal(sl_raw)) if sl_raw is not None else None
    tp_targets = _normalize_tp_targets(merged.get("tp_targets"))

    source = str(merged.get("source") or "NL_DRAFT").strip().upper()
    if source not in TRADE_INTENT_SOURCES:
        raise BridgeError("TRADE_DRAFT_INVALID")

    account_scope = str(merged.get("account_scope") or default_account_scope).strip()
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", account_scope):
        raise BridgeError("TRADE_DRAFT_INVALID")

    revision = merged.get("revision", 1)
    if type(revision) is not int or revision < 1:
        raise BridgeError("TRADE_DRAFT_INVALID")

    episode_id = merged.get("episode_id")
    if episode_id is not None and (not isinstance(episode_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", episode_id)):
        raise BridgeError("TRADE_DRAFT_INVALID")

    return {
        "source": source,
        "episode_id": episode_id,
        "symbol": symbol,
        "action": action,
        "side": side,
        "order_type": order_type,
        "quantity": quantity,
        "price": price,
        "tp_targets": tp_targets,
        "sl_price": sl_price,
        "account_scope": account_scope,
        "revision": revision,
    }


def _build_order_plan_instance(**kwargs: Any) -> Any:
    from dataclasses import fields as dataclass_fields
    from .trade_cards import OrderPlanV1

    if is_dataclass(OrderPlanV1):
        known = {f.name for f in dataclass_fields(OrderPlanV1)}
        filtered = {k: v for k, v in kwargs.items() if k in known}
        return OrderPlanV1(**filtered)
    return OrderPlanV1(**kwargs)


def build_offline_order_plan(
    intent: Any,
    *,
    account_mode: str = "OFFLINE_PREVIEW",
    position_mode: str = "ONE_WAY",
    reference_price: Any = None,
    risk_unit_usdt: Any = None,
) -> Any:
    """Build a deterministic OrderPlanV1 preview when no external TRADE-01B planner is injected.

    Safety & truthfulness invariants (C-BLOCK-01 / C-BLOCK-02):
    - Strictly limited to supported entry draft actions (OPEN_POSITION, ADD_POSITION).
      Non-entry or context-dependent actions (CANCEL_ORDER, AMEND_ORDER, SET_TP_SL,
      REPLACE_TP_SL, REDUCE_POSITION, CLOSE_POSITION) fail closed with valid=False,
      legs=(), and machine-readable rejection reasons rather than fabricating legs.
    - estimated_risk_r represents true risk in R units (stop_loss_usdt / risk_unit_usdt)
      when risk_unit_usdt is explicitly supplied, otherwise None (UNAVAILABLE) — NEVER
      reward_distance / stop_distance.
    - reward_risk_ratio is exposed separately when entry, SL, and TP are known.
    - estimated_fee is UNAVAILABLE whenever an entry reference price is absent (never
      substitutes a TP/SL price and never silently emits 0.0000).
    """
    from .trade_cards import OrderLegV1, TradeAction, get_contract_field

    intent_id = str(get_contract_field(intent, "intent_id"))
    revision = int(get_contract_field(intent, "revision"))
    symbol = str(get_contract_field(intent, "symbol"))
    action = str(get_contract_field(intent, "action"))
    side = str(get_contract_field(intent, "side"))
    order_type = str(get_contract_field(intent, "order_type"))
    qty_dec = _parse_positive_decimal(get_contract_field(intent, "quantity"))
    price_raw = get_contract_field(intent, "price")
    price_dec = _parse_positive_decimal(price_raw) if price_raw is not None else None
    ref_price_dec = _parse_positive_decimal(reference_price) if reference_price is not None else None
    risk_unit_dec = _parse_positive_decimal(risk_unit_usdt) if risk_unit_usdt is not None else None
    sl_raw = get_contract_field(intent, "sl_price")
    sl_dec = _parse_positive_decimal(sl_raw) if sl_raw is not None else None
    tp_raw = get_contract_field(intent, "tp_targets") or ()
    tp_decs = [_parse_positive_decimal(item["price"] if isinstance(item, Mapping) else item) for item in tp_raw]
    account_scope = str(get_contract_field(intent, "account_scope"))

    risk_direction = (
        "REDUCING"
        if action in {
            TradeAction.REDUCE_POSITION.value,
            TradeAction.CLOSE_POSITION.value,
            TradeAction.CANCEL_ORDER.value,
        }
        else "INCREASING"
    )

    if action not in OFFLINE_FALLBACK_SUPPORTED_ACTIONS:
        rejection_reasons: list[str] = [f"OFFLINE_FALLBACK_UNSUPPORTED_ACTION:{action}"]
        if action in {TradeAction.CANCEL_ORDER.value, TradeAction.AMEND_ORDER.value}:
            rejection_reasons.append("TARGET_ORDER_ID_REQUIRED_FOR_TRADE01B_PLANNER")
        elif action in {TradeAction.SET_TP_SL.value, TradeAction.REPLACE_TP_SL.value}:
            rejection_reasons.append("POSITION_AND_PROTECTION_CONTEXT_REQUIRED_FOR_TRADE01B_PLANNER")
        elif action in {TradeAction.REDUCE_POSITION.value, TradeAction.CLOSE_POSITION.value}:
            rejection_reasons.append("POSITION_CONTEXT_REQUIRED_FOR_TRADE01B_PLANNER")

        plan_payload = {
            "schema": "QUANT_ORDER_PLAN_V1",
            "intent_id": intent_id,
            "revision": revision,
            "symbol": symbol,
            "action": action,
            "side": side,
            "account_scope": account_scope,
            "account_mode": account_mode,
            "position_mode": position_mode,
            "risk_direction": risk_direction,
            "estimated_fee": "UNAVAILABLE",
            "estimated_risk_r": None,
            "reward_risk_ratio": None,
            "legs": [],
            "rejection_reasons": rejection_reasons,
        }
        return _build_order_plan_instance(
            legs=(),
            risk_direction=risk_direction,
            estimated_fee="UNAVAILABLE",
            estimated_risk_r=None,
            reward_risk_ratio=None,
            account_mode=account_mode,
            position_mode=position_mode,
            plan_sha256=digest(plan_payload),
            valid=False,
            rejection_reasons=tuple(rejection_reasons),
        )

    rejection_reasons = []
    if order_type == "LIMIT" and price_dec is None:
        rejection_reasons.append("LIMIT_ORDER_PRICE_REQUIRED")

    # Entry reference price comes ONLY from explicit entry limit price or explicit caller reference_price.
    # Never substitute TP or SL prices for a missing market entry price.
    entry_ref = price_dec if price_dec is not None else ref_price_dec
    sl_valid_side = True
    tp_valid_side = True
    if entry_ref is not None:
        if sl_dec is not None:
            if side == "BUY" and sl_dec >= entry_ref:
                rejection_reasons.append("BUY_SL_MUST_BE_BELOW_ENTRY")
                sl_valid_side = False
            elif side == "SELL" and sl_dec <= entry_ref:
                rejection_reasons.append("SELL_SL_MUST_BE_ABOVE_ENTRY")
                sl_valid_side = False
        for idx, tp_dec in enumerate(tp_decs, start=1):
            if side == "BUY" and tp_dec <= entry_ref:
                rejection_reasons.append(f"BUY_TP{idx}_MUST_BE_ABOVE_ENTRY")
                tp_valid_side = False
            elif side == "SELL" and tp_dec >= entry_ref:
                rejection_reasons.append(f"SELL_TP{idx}_MUST_BE_BELOW_ENTRY")
                tp_valid_side = False
    elif sl_dec is not None and tp_decs:
        for idx, tp_dec in enumerate(tp_decs, start=1):
            if side == "BUY" and tp_dec <= sl_dec:
                rejection_reasons.append(f"BUY_TP{idx}_MUST_BE_ABOVE_SL")
                tp_valid_side = False
            elif side == "SELL" and tp_dec >= sl_dec:
                rejection_reasons.append(f"SELL_TP{idx}_MUST_BE_BELOW_SL")
                tp_valid_side = False

    opposite_side = "SELL" if side == "BUY" else "BUY"
    position_side = "BOTH" if position_mode == "ONE_WAY" else ("LONG" if side == "BUY" else "SHORT")

    def _coid(leg_role: str) -> str:
        return "q14_" + digest(["QUANT_TRADE_COID_V1", intent_id, revision, leg_role])[:24]

    legs: list[OrderLegV1] = [
        OrderLegV1(
            leg_role="ENTRY",
            client_order_id=_coid("ENTRY"),
            symbol=symbol,
            side=side,
            position_side=position_side,
            order_type=order_type,
            quantity=_format_decimal(qty_dec),
            price=_format_decimal(price_dec) if price_dec is not None else None,
            stop_price=None,
            reduce_only=False,
            time_in_force="GTC" if order_type == "LIMIT" else None,
            is_algo=False,
        )
    ]

    if tp_decs:
        tp_count = len(tp_decs)
        per_tp = (qty_dec / Decimal(tp_count)).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)
        remaining = qty_dec
        for idx, tp_dec in enumerate(tp_decs, start=1):
            leg_qty = remaining if idx == tp_count else min(per_tp, remaining)
            remaining = max(Decimal("0"), remaining - leg_qty)
            if leg_qty <= 0:
                continue
            legs.append(
                OrderLegV1(
                    leg_role=f"TP_{idx}",
                    client_order_id=_coid(f"TP_{idx}"),
                    symbol=symbol,
                    side=opposite_side,
                    position_side=position_side,
                    order_type="TAKE_PROFIT_MARKET",
                    quantity=_format_decimal(leg_qty),
                    price=None,
                    stop_price=_format_decimal(tp_dec),
                    reduce_only=True,
                    time_in_force=None,
                    is_algo=True,
                )
            )

    if sl_dec is not None:
        legs.append(
            OrderLegV1(
                leg_role="SL",
                client_order_id=_coid("SL"),
                symbol=symbol,
                side=opposite_side,
                position_side=position_side,
                order_type="STOP_MARKET",
                quantity=_format_decimal(qty_dec),
                price=None,
                stop_price=_format_decimal(sl_dec),
                reduce_only=True,
                time_in_force=None,
                is_algo=True,
            )
        )

    fee_rate = _MAKER_FEE_RATE if order_type == "LIMIT" else _TAKER_FEE_RATE
    estimated_fee = (
        format((qty_dec * entry_ref * fee_rate).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP), "f")
        if entry_ref is not None
        else "UNAVAILABLE"
    )

    estimated_risk_r: str | None = None
    reward_risk_ratio: str | None = None
    if entry_ref is not None and sl_dec is not None and sl_dec != entry_ref and sl_valid_side:
        stop_dist = abs(entry_ref - sl_dec)
        if risk_unit_dec is not None:
            stop_loss_usdt = stop_dist * qty_dec
            estimated_risk_r = format((stop_loss_usdt / risk_unit_dec).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")
        if tp_decs and tp_valid_side and stop_dist > 0:
            reward_dist = abs(tp_decs[0] - entry_ref)
            reward_risk_ratio = format((reward_dist / stop_dist).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")

    legs_tuple = tuple(legs)
    plan_payload = {
        "schema": "QUANT_ORDER_PLAN_V1",
        "intent_id": intent_id,
        "revision": revision,
        "symbol": symbol,
        "action": action,
        "side": side,
        "account_scope": account_scope,
        "account_mode": account_mode,
        "position_mode": position_mode,
        "risk_direction": risk_direction,
        "estimated_fee": estimated_fee,
        "estimated_risk_r": estimated_risk_r,
        "reward_risk_ratio": reward_risk_ratio,
        "legs": [asdict(leg) if is_dataclass(leg) else dict(leg) for leg in legs_tuple],
    }
    plan_sha256 = digest(plan_payload)
    return _build_order_plan_instance(
        legs=legs_tuple,
        risk_direction=risk_direction,
        estimated_fee=estimated_fee,
        estimated_risk_r=estimated_risk_r,
        reward_risk_ratio=reward_risk_ratio,
        account_mode=account_mode,
        position_mode=position_mode,
        plan_sha256=plan_sha256,
        valid=len(rejection_reasons) == 0,
        rejection_reasons=tuple(rejection_reasons),
    )


def draft_trade_intent(
    origin: FeishuOrigin,
    request: Mapping[str, Any],
    *,
    policy: Path,
    state_dir: Path | None = None,
    planner: Any = None,
    trade_mode: str = "DISABLED",
    signing_key: bytes | None = None,
    expires_at_ms: int | None = None,
) -> dict[str, Any]:
    """Convert an authenticated Owner NL request into a previewed TradeIntentV1 + confirmation card.

    NEVER executes or submits an exchange order directly. Only the authenticated
    Owner confirmation callback invokes TradeCoordinator.
    """
    from .trade_cards import (
        AUTONOMOUS_TRADING_ENABLED,
        LIVE_TRADING_ENABLED,
        TRADE_API_KEY_STATUS,
        TradeOrderState,
        build_trade_intent,
        get_contract_field,
        intent_to_dict,
        normalize_trade_mode,
        order_plan_to_dict,
        render_trade_confirmation_card,
    )

    authorize(origin, policy)
    if not isinstance(request, Mapping) or not set(request) <= _TRADE_DRAFT_REQUEST_KEYS:
        raise BridgeError("TRADE_DRAFT_INVALID")

    mode = normalize_trade_mode(trade_mode)
    nl_text = request.get("nl_text") if "nl_text" in request else request.get("text")
    overrides = {
        k: request[k]
        for k in (
            "source",
            "episode_id",
            "symbol",
            "action",
            "side",
            "order_type",
            "quantity",
            "price",
            "tp_targets",
            "sl_price",
            "account_scope",
            "revision",
        )
        if k in request
    }
    parsed = parse_nl_trade_request(nl_text, overrides=overrides)

    owner_principal = "human:" + digest(["feishu-human", origin.sender_open_id])
    explicit_intent_id = request.get("intent_id")
    if explicit_intent_id is not None:
        if not isinstance(explicit_intent_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{4,64}", explicit_intent_id):
            raise BridgeError("TRADE_DRAFT_INVALID")
        intent_id = explicit_intent_id
    else:
        intent_id = "ti_" + digest([
            "QUANT_TRADE_INTENT_V1",
            owner_principal,
            origin.chat_id,
            origin.message_id,
            parsed["symbol"],
            parsed["action"],
            parsed["side"],
            parsed["quantity"],
            parsed["price"],
            parsed["revision"],
        ])[:28]

    intent = build_trade_intent(
        intent_id=intent_id,
        revision=parsed["revision"],
        source=parsed["source"],
        episode_id=parsed["episode_id"],
        symbol=parsed["symbol"],
        action=parsed["action"],
        side=parsed["side"],
        order_type=parsed["order_type"],
        quantity=parsed["quantity"],
        price=parsed["price"],
        tp_targets=parsed["tp_targets"],
        sl_price=parsed["sl_price"],
        account_scope=parsed["account_scope"],
        created_at_ms=origin.time_ms,
    )

    if planner is not None:
        if hasattr(planner, "plan") and callable(planner.plan):
            order_plan = planner.plan(intent)
        elif hasattr(planner, "build_plan") and callable(planner.build_plan):
            order_plan = planner.build_plan(intent)
        elif callable(planner):
            order_plan = planner(intent)
        else:
            raise BridgeError("TRADE_PLANNER_INVALID")
    else:
        order_plan = build_offline_order_plan(
            intent,
            account_mode=str(request.get("account_mode") or "OFFLINE_PREVIEW"),
            position_mode=str(request.get("position_mode") or "ONE_WAY"),
            reference_price=request.get("reference_price"),
            risk_unit_usdt=request.get("risk_unit_usdt"),
        )

    plan_valid = bool(get_contract_field(order_plan, "valid", False))
    draft_state = TradeOrderState.PREVIEWED.value if plan_valid else TradeOrderState.REJECTED.value
    effective_expiry = expires_at_ms if expires_at_ms is not None else origin.time_ms + DRAFT_DEFAULT_TTL_MS

    confirmation_card = render_trade_confirmation_card(
        intent,
        order_plan,
        trade_mode=mode,
        chat_id=origin.chat_id if signing_key is not None else None,
        sender_open_id=origin.sender_open_id if signing_key is not None else None,
        signing_key=signing_key,
        expires_at_ms=effective_expiry,
    )

    intent_dict = intent_to_dict(intent)
    plan_dict = order_plan_to_dict(order_plan)

    if state_dir is not None:
        draft_db = Path(state_dir) / TRADE_DRAFT_DB
        with review_db(draft_db, _TRADE_DRAFT_APP_ID, schema=_TRADE_DRAFT_SCHEMA) as db:
            db.execute(
                "INSERT OR REPLACE INTO trade_drafts VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    intent_dict["intent_id"],
                    intent_dict["revision"],
                    owner_principal,
                    intent_dict["symbol"],
                    intent_dict["action"],
                    intent_dict["side"],
                    draft_state,
                    mode,
                    plan_dict["plan_sha256"],
                    origin.time_ms,
                    json.dumps(intent_dict, ensure_ascii=False, sort_keys=True),
                    json.dumps(plan_dict, ensure_ascii=False, sort_keys=True),
                ),
            )

    return {
        "schema": "QUANT_TRADE_DRAFT_V1",
        "owner_principal": owner_principal,
        "state": draft_state,
        "trade_mode": mode,
        "trade_api_key": TRADE_API_KEY_STATUS,
        "live_trading": LIVE_TRADING_ENABLED,
        "autonomous_trading": AUTONOMOUS_TRADING_ENABLED,
        "execution_triggered": False,
        "requires_owner_confirmation": True,
        "expires_at_ms": effective_expiry,
        "intent": intent_dict,
        "order_plan": plan_dict,
        "confirmation_card": confirmation_card,
    }


def query_trade_status(
    origin: FeishuOrigin,
    request: Mapping[str, Any] | None,
    *,
    policy: Path,
    state_dir: Path | None = None,
    coordinator: Any = None,
    trade_mode: str = "DISABLED",
) -> dict[str, Any]:
    """Read-only status lookup for drafted or coordinator-tracked trade intents.

    Strictly distinguishes ACKNOWLEDGED from FILLED and never executes or mutates orders.
    """
    from .trade_cards import (
        AUTONOMOUS_TRADING_ENABLED,
        LIVE_TRADING_ENABLED,
        TRADE_API_KEY_STATUS,
        get_contract_field,
        normalize_trade_mode,
    )

    authorize(origin, policy)
    args = {} if request is None else dict(request)
    if not set(args) <= _TRADE_STATUS_REQUEST_KEYS:
        raise BridgeError("TRADE_STATUS_INVALID")

    intent_id = args.get("intent_id")
    if intent_id is not None and (not isinstance(intent_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{4,64}", intent_id)):
        raise BridgeError("TRADE_STATUS_INVALID")
    symbol = args.get("symbol")
    if symbol is not None:
        if not isinstance(symbol, str) or not re.fullmatch(r"[A-Z0-9]{2,15}USDT", symbol.strip().upper()):
            raise BridgeError("TRADE_STATUS_INVALID")
        symbol = symbol.strip().upper()
    limit = args.get("limit", 10)
    if type(limit) is not int or not 1 <= limit <= 50:
        raise BridgeError("TRADE_STATUS_INVALID")

    mode = normalize_trade_mode(trade_mode)
    owner_principal = "human:" + digest(["feishu-human", origin.sender_open_id])
    items: list[dict[str, Any]] = []

    if coordinator is not None:
        raw_results: list[Any] = []
        if intent_id is not None:
            if hasattr(coordinator, "get_status") and callable(coordinator.get_status):
                res = coordinator.get_status(intent_id)
            elif hasattr(coordinator, "status") and callable(coordinator.status):
                res = coordinator.status(intent_id)
            else:
                res = None
            if res is not None:
                raw_results.append(res)
        elif hasattr(coordinator, "list_statuses") and callable(coordinator.list_statuses):
            raw_results.extend(coordinator.list_statuses(symbol=symbol, limit=limit))
        elif hasattr(coordinator, "list_recent") and callable(coordinator.list_recent):
            raw_results.extend(coordinator.list_recent(symbol=symbol, limit=limit))

        for entry in raw_results[:limit]:
            st = str(get_contract_field(entry, "state") or "UNKNOWN").upper()
            serialized = asdict(entry) if is_dataclass(entry) and not isinstance(entry, type) else dict(entry)
            items.append({
                "source": "COORDINATOR",
                "intent_id": str(get_contract_field(entry, "intent_id")),
                "revision": int(get_contract_field(entry, "revision", 1)),
                "state": st,
                "is_acknowledged_not_filled": st == "ACKNOWLEDGED",
                "is_filled": st == "FILLED",
                "reconcile_required": bool(get_contract_field(entry, "reconcile_required", False)),
                "execution_result": serialized,
            })

    if not items and state_dir is not None:
        draft_db = Path(state_dir) / TRADE_DRAFT_DB
        if draft_db.exists():
            with review_db(draft_db, _TRADE_DRAFT_APP_ID, schema=_TRADE_DRAFT_SCHEMA) as db:
                if intent_id is not None:
                    rows = db.execute(
                        "SELECT * FROM trade_drafts WHERE owner_principal=? AND intent_id=? ORDER BY revision DESC LIMIT ?",
                        (owner_principal, intent_id, limit),
                    ).fetchall()
                elif symbol is not None:
                    rows = db.execute(
                        "SELECT * FROM trade_drafts WHERE owner_principal=? AND symbol=? ORDER BY created_at_ms DESC LIMIT ?",
                        (owner_principal, symbol, limit),
                    ).fetchall()
                else:
                    rows = db.execute(
                        "SELECT * FROM trade_drafts WHERE owner_principal=? ORDER BY created_at_ms DESC LIMIT ?",
                        (owner_principal, limit),
                    ).fetchall()
            for row in rows:
                st = str(row["state"]).upper()
                items.append({
                    "source": "LOCAL_DRAFT",
                    "intent_id": row["intent_id"],
                    "revision": row["revision"],
                    "symbol": row["symbol"],
                    "action": row["action"],
                    "side": row["side"],
                    "state": st,
                    "trade_mode": row["trade_mode"],
                    "plan_sha256": row["plan_sha256"],
                    "created_at_ms": row["created_at_ms"],
                    "is_acknowledged_not_filled": st == "ACKNOWLEDGED",
                    "is_filled": st == "FILLED",
                    "reconcile_required": False,
                    "intent": json.loads(row["intent_json"]),
                    "order_plan": json.loads(row["order_plan_json"]),
                })

    return {
        "schema": "QUANT_TRADE_STATUS_V1",
        "owner_principal": owner_principal,
        "trade_mode": mode,
        "trade_api_key": TRADE_API_KEY_STATUS,
        "live_trading": LIVE_TRADING_ENABLED,
        "autonomous_trading": AUTONOMOUS_TRADING_ENABLED,
        "execution_triggered": False,
        "count": len(items),
        "items": items,
    }


def derive_trade_journal_link_id(intent_id: str, exchange_order_id: str | int) -> str:
    """Derive a stable ManualTradeJournal trade_id from (intent_id, exchange_order_id)."""
    if not isinstance(intent_id, str) or not intent_id.strip():
        raise BridgeError("TRADE_JOURNAL_LINK_INVALID")
    order_str = str(exchange_order_id).strip()
    if not order_str:
        raise BridgeError("TRADE_JOURNAL_LINK_INVALID")
    return "trd_" + digest(["QUANT_TRADE_JOURNAL_LINK_V1", intent_id.strip(), order_str])[:24]


def _safe_tag(prefix: str, raw: str) -> str:
    cleaned = _SAFE_TAG_RE.sub("_", raw.strip())
    max_body = 40 - len(prefix)
    return f"{prefix}{cleaned[:max_body]}"


def _classify_filled_leg_role(
    leg: Any,
    *,
    intent_action: str,
    intent_side: str,
    coid_role_map: Mapping[str, str],
    total_filled_legs: int,
) -> tuple[str, str]:
    """Classify one filled leg into ('ENTRY' | 'EXIT', normalized_role_label).

    Fail-closed: when an OPEN/ADD intent has multiple filled legs and a leg carries
    no role/order_type/side/reduce_only/is_algo/client_order_id/order_plan signal,
    raise BridgeError('TRADE_JOURNAL_LEG_ROLE_AMBIGUOUS') rather than double-counting.
    """
    from .trade_cards import TradeAction, get_contract_field

    raw_role = get_contract_field(leg, "leg_role") or get_contract_field(leg, "role")
    coid = str(get_contract_field(leg, "client_order_id") or "").strip()
    if raw_role is None and coid and coid in coid_role_map:
        raw_role = coid_role_map[coid]

    if raw_role is not None and str(raw_role).strip():
        role = str(raw_role).strip().upper()
        if role in {"ENTRY", "OPEN", "OPEN_POSITION", "ADD", "ADD_POSITION"}:
            return "ENTRY", role
        if (
            role.startswith("TP")
            or role.startswith("TAKE_PROFIT")
            or role.startswith("SL")
            or role.startswith("STOP")
            or role in {"EXIT", "PROTECTIVE_EXIT", "REDUCE", "REDUCE_POSITION", "CLOSE", "CLOSE_POSITION"}
        ):
            return "EXIT", role

    order_type = str(get_contract_field(leg, "order_type") or "").strip().upper()
    if order_type in _PROTECTIVE_ORDER_TYPES:
        role_lbl = "TP" if "TAKE_PROFIT" in order_type else "SL"
        return "EXIT", role_lbl

    is_entry_intent = intent_action in {TradeAction.OPEN_POSITION.value, TradeAction.ADD_POSITION.value}
    if not is_entry_intent:
        return "EXIT", intent_action

    if bool(get_contract_field(leg, "is_algo", False)) or bool(get_contract_field(leg, "reduce_only", False)):
        return "EXIT", "PROTECTIVE_EXIT"

    leg_side = get_contract_field(leg, "side")
    if isinstance(leg_side, str) and leg_side.strip().upper() in {"BUY", "SELL"}:
        if leg_side.strip().upper() != intent_side:
            return "EXIT", "PROTECTIVE_EXIT"
        return "ENTRY", "ENTRY"

    if coid:
        if _COID_TP_RE.search(coid):
            return "EXIT", "TP"
        if _COID_SL_RE.search(coid):
            return "EXIT", "SL"

    if total_filled_legs == 1:
        return "ENTRY", "ENTRY"

    raise BridgeError("TRADE_JOURNAL_LEG_ROLE_AMBIGUOUS")


def _weighted_avg_price(legs: Sequence[Mapping[str, Any]]) -> str | None:
    weighted_sum = Decimal("0")
    total_qty = Decimal("0")
    for leg in legs:
        raw_price = leg.get("avg_price")
        if raw_price is None:
            continue
        price_dec = _parse_positive_decimal(raw_price, field_error="TRADE_JOURNAL_LINK_INVALID")
        qty_dec = leg["executed_qty"]
        weighted_sum += price_dec * qty_dec
        total_qty += qty_dec
    if total_qty <= 0:
        return None
    avg = (weighted_sum / total_qty).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)
    return _format_decimal(avg)


def link_execution_result_to_journal(
    execution_result: Any,
    *,
    intent: Any,
    journal: Any,
    operator_id: str,
    reported_venue_ms: int,
    linked_card_id: str | None = None,
    linkage_type: str | None = None,
    trade_id: str | None = None,
    order_plan: Any = None,
    realized_pnl_usdt: str | None = None,
    fees_usdt: str | None = None,
    funding_usdt: str | None = None,
    note: str = "",
    recorded_wall_ms: int | None = None,
    hypothetical_outcome: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Link a reconciled ExecutionResultV1 (intent_id + exchange_order_id) to ManualTradeJournal.

    Enforces:
    - Reconciled fills only (PARTIALLY_FILLED / FILLED with reconcile_required=False and exchange_order_id).
    - ACKNOWLEDGED orders are strictly rejected (never treated as filled).
    - Lifecycle-role separation (C-BLOCK-03): entry quantity sums ONLY entry leg(s); protective
      TP/SL and exit fills are emitted as separate TRADE_PARTIAL_CLOSE / TRADE_CLOSE events with
      their own exact exchange_order_id and executed_qty (never added to entry quantity_base).
    - Realized fills are NEVER blended with hypothetical research outcomes.
    """
    from .trade_cards import TradeAction, TradeMode, get_contract_field, normalize_trade_mode

    mode = normalize_trade_mode(get_contract_field(execution_result, "mode"))
    if mode == TradeMode.DISABLED.value:
        raise BridgeError("TRADE_MODE_DISABLED")

    state = str(get_contract_field(execution_result, "state") or "").upper()
    reconcile_required = bool(get_contract_field(execution_result, "reconcile_required", False))
    if state not in RECONCILED_FILL_STATES or reconcile_required:
        raise BridgeError("TRADE_FILL_NOT_RECONCILED")

    intent_id = str(get_contract_field(execution_result, "intent_id") or "")
    revision = int(get_contract_field(execution_result, "revision", 1))
    if not intent_id or intent_id != str(get_contract_field(intent, "intent_id") or ""):
        raise BridgeError("TRADE_JOURNAL_LINK_MISMATCH")

    symbol = str(get_contract_field(intent, "symbol") or "").upper()
    action = str(get_contract_field(intent, "action") or "").upper()
    side = str(get_contract_field(intent, "side") or "").upper()
    if side not in {"BUY", "SELL"}:
        raise BridgeError("TRADE_JOURNAL_LINK_INVALID")

    if action == TradeAction.OPEN_POSITION.value:
        primary_event_kind = "TRADE_OPEN"
        direction = "LONG" if side == "BUY" else "SHORT"
    elif action == TradeAction.ADD_POSITION.value:
        primary_event_kind = "TRADE_ADD"
        direction = "LONG" if side == "BUY" else "SHORT"
    elif action == TradeAction.REDUCE_POSITION.value:
        primary_event_kind = "TRADE_PARTIAL_CLOSE"
        direction = "LONG" if side == "SELL" else "SHORT"
    elif action == TradeAction.CLOSE_POSITION.value:
        primary_event_kind = "TRADE_CLOSE"
        direction = "LONG" if side == "SELL" else "SHORT"
    else:
        raise BridgeError("TRADE_JOURNAL_LINK_ACTION_UNSUPPORTED")

    coid_role_map: dict[str, str] = {}
    if order_plan is not None:
        for planned_leg in tuple(get_contract_field(order_plan, "legs") or ()):
            p_coid = str(get_contract_field(planned_leg, "client_order_id") or "").strip()
            p_role = get_contract_field(planned_leg, "leg_role") or get_contract_field(planned_leg, "role")
            if p_coid and p_role is not None and str(p_role).strip():
                coid_role_map[p_coid] = str(p_role).strip().upper()

    leg_results = tuple(get_contract_field(execution_result, "leg_results") or ())
    raw_filled: list[tuple[Any, dict[str, Any]]] = []
    for leg in leg_results:
        ex_id = get_contract_field(leg, "exchange_order_id")
        exec_qty = get_contract_field(leg, "executed_qty")
        if ex_id is None or str(ex_id).strip() == "":
            continue
        if exec_qty is not None:
            try:
                qty_dec = Decimal(str(exec_qty))
            except (InvalidOperation, ValueError):
                continue
            if not qty_dec.is_finite() or qty_dec <= 0:
                continue
            raw_filled.append((
                leg,
                {
                    "exchange_order_id": str(ex_id).strip(),
                    "client_order_id": get_contract_field(leg, "client_order_id"),
                    "executed_qty": qty_dec,
                    "avg_price": get_contract_field(leg, "avg_price"),
                    "status": str(get_contract_field(leg, "status") or state).upper(),
                    "fees_usdt": get_contract_field(leg, "fees_usdt"),
                    "realized_pnl_usdt": get_contract_field(leg, "realized_pnl_usdt"),
                    "reported_venue_ms": get_contract_field(leg, "reported_venue_ms"),
                },
            ))

    if not raw_filled:
        raise BridgeError("TRADE_FILL_NOT_RECONCILED")

    entry_legs: list[dict[str, Any]] = []
    exit_legs: list[dict[str, Any]] = []
    for raw_leg, info in raw_filled:
        bucket, role_label = _classify_filled_leg_role(
            raw_leg,
            intent_action=action,
            intent_side=side,
            coid_role_map=coid_role_map,
            total_filled_legs=len(raw_filled),
        )
        enriched = info | {"role": role_label, "lifecycle_bucket": bucket}
        if bucket == "ENTRY":
            entry_legs.append(enriched)
        else:
            exit_legs.append(enriched)

    all_filled_ordered = [*entry_legs, *exit_legs]
    all_order_ids = tuple(dict.fromkeys(leg["exchange_order_id"] for leg in all_filled_ordered))
    numeric_order_ids = tuple(sorted({int(oid) for oid in all_order_ids if oid.isdigit()}))

    sl_raw = get_contract_field(intent, "sl_price")
    planned_stop_price = _format_decimal(_parse_positive_decimal(sl_raw, field_error="TRADE_JOURNAL_LINK_INVALID")) if sl_raw is not None else None
    tp_targets = get_contract_field(intent, "tp_targets") or ()
    planned_tp_price = None
    if tp_targets:
        first_tp = tp_targets[0]
        planned_tp_price = _format_decimal(
            _parse_positive_decimal(first_tp["price"] if isinstance(first_tp, Mapping) else first_tp, field_error="TRADE_JOURNAL_LINK_INVALID")
        )

    if mode == TradeMode.SIMULATION.value:
        reconciliation_status = "MATCHED_SYNTHETIC_SNAPSHOT"
        exchange_fill_verification = "SYNTHETIC_SNAPSHOT_ONLY"
    else:
        reconciliation_status = "MATCHED_LAYER2_SNAPSHOT"
        exchange_fill_verification = "LAYER2_SNAPSHOT_MATCHED"

    effective_linkage_type = (
        linkage_type
        if linkage_type is not None
        else ("PRIMARY_SIGNAL_ALIGNED" if linked_card_id is not None else "NO_CARD_DISCRETIONARY")
    )

    emitted_events: list[dict[str, Any]] = []
    exit_events: list[dict[str, Any]] = []
    protective_exit_fills: list[dict[str, Any]] = []

    if action in {TradeAction.OPEN_POSITION.value, TradeAction.ADD_POSITION.value} and entry_legs:
        primary_leg = entry_legs[0]
        primary_order_id = primary_leg["exchange_order_id"]
        resolved_trade_id = trade_id or derive_trade_journal_link_id(intent_id, primary_order_id)
        if primary_event_kind != "TRADE_OPEN" and trade_id is None:
            existing = journal.list_events(missing_ok=True)
            if not any(ev["trade_id"] == resolved_trade_id for ev in existing):
                raise BridgeError("TRADE_JOURNAL_BASE_TRADE_REQUIRED")

        entry_qty = sum((leg["executed_qty"] for leg in entry_legs), Decimal("0"))
        if primary_event_kind == "TRADE_OPEN" and sum(
            (leg["executed_qty"] for leg in exit_legs), Decimal("0")
        ) > entry_qty:
            raise BridgeError("TRADE_JOURNAL_OVER_CLOSE")
        entry_avg_price = _weighted_avg_price(entry_legs)
        entry_op_event_id = "fill:" + digest([
            "QUANT_TRADE_FILL_LINK_V1",
            intent_id,
            revision,
            primary_order_id,
            state,
            primary_event_kind,
            "ENTRY",
        ])[:48]
        entry_tags = [
            _safe_tag("intent:", intent_id),
            _safe_tag("order:", primary_order_id),
            _safe_tag("role:", primary_leg["role"]),
            _safe_tag("mode:", mode),
            "trade01_reconciled_fill",
        ]
        entry_base_note = (
            f"intent_id={intent_id} rev={revision} role={primary_leg['role']} "
            f"exchange_order_id={primary_order_id} state={state} mode={mode}"
        )
        entry_note = f"{entry_base_note} | {note}".strip() if note else entry_base_note
        entry_event = journal.record_event(
            trade_id=resolved_trade_id,
            event_kind=primary_event_kind,
            operator_id=operator_id,
            operator_event_id=entry_op_event_id,
            symbol=symbol,
            direction=direction,
            reported_venue_ms=reported_venue_ms,
            linkage_type=effective_linkage_type,
            linked_card_id=linked_card_id,
            reconciliation_status=reconciliation_status,
            exchange_fill_verification=exchange_fill_verification,
            entry_price=entry_avg_price,
            exit_price=None,
            quantity_base=_format_decimal(entry_qty),
            planned_stop_price=planned_stop_price,
            planned_tp_price=planned_tp_price,
            realized_pnl_usdt=None if exit_legs else realized_pnl_usdt,
            fees_usdt=primary_leg.get("fees_usdt") if primary_leg.get("fees_usdt") is not None else fees_usdt,
            funding_usdt=funding_usdt,
            note=entry_note[:2000],
            tags=entry_tags,
            recorded_wall_ms=recorded_wall_ms,
        )
        emitted_events.append(entry_event)

        # Emit protective TP/SL / exit fills as separate close or partial-close events.
        cumulative_exit_qty = Decimal("0")
        for idx, ex_leg in enumerate(exit_legs):
            ex_qty = ex_leg["executed_qty"]
            cumulative_exit_qty += ex_qty
            is_last_exit = idx == len(exit_legs) - 1
            exit_event_kind = "TRADE_CLOSE" if cumulative_exit_qty >= entry_qty else "TRADE_PARTIAL_CLOSE"
            ex_price_raw = ex_leg["avg_price"]
            ex_price_str = (
                _format_decimal(_parse_positive_decimal(ex_price_raw, field_error="TRADE_JOURNAL_LINK_INVALID"))
                if ex_price_raw is not None
                else None
            )
            ex_order_id = ex_leg["exchange_order_id"]
            ex_role = ex_leg["role"]
            ex_venue_ms = ex_leg.get("reported_venue_ms")
            effective_ex_venue_ms = ex_venue_ms if isinstance(ex_venue_ms, int) and ex_venue_ms >= reported_venue_ms else reported_venue_ms
            ex_op_event_id = "fill:" + digest([
                "QUANT_TRADE_FILL_LINK_V1",
                intent_id,
                revision,
                ex_order_id,
                ex_role,
                exit_event_kind,
                _format_decimal(ex_qty),
            ])[:48]
            ex_tags = [
                _safe_tag("intent:", intent_id),
                _safe_tag("order:", ex_order_id),
                _safe_tag("role:", ex_role),
                _safe_tag("mode:", mode),
                "trade01_reconciled_fill",
            ]
            ex_note = (
                f"intent_id={intent_id} rev={revision} role={ex_role} "
                f"exchange_order_id={ex_order_id} state={ex_leg['status']} mode={mode}"
            )
            ex_pnl = ex_leg.get("realized_pnl_usdt")
            if ex_pnl is None and is_last_exit:
                ex_pnl = realized_pnl_usdt
            ex_event = journal.record_event(
                trade_id=resolved_trade_id,
                event_kind=exit_event_kind,
                operator_id=operator_id,
                operator_event_id=ex_op_event_id,
                symbol=symbol,
                direction=direction,
                reported_venue_ms=effective_ex_venue_ms,
                linkage_type=effective_linkage_type,
                linked_card_id=linked_card_id,
                reconciliation_status=reconciliation_status,
                exchange_fill_verification=exchange_fill_verification,
                entry_price=None,
                exit_price=ex_price_str,
                quantity_base=_format_decimal(ex_qty),
                enforce_position_quantity=True,
                planned_stop_price=planned_stop_price,
                planned_tp_price=planned_tp_price,
                realized_pnl_usdt=ex_pnl,
                fees_usdt=ex_leg.get("fees_usdt"),
                funding_usdt=None,
                note=ex_note[:2000],
                tags=ex_tags,
                recorded_wall_ms=recorded_wall_ms,
            )
            emitted_events.append(ex_event)
            exit_events.append(ex_event)
            protective_exit_fills.append({
                "role": ex_role,
                "event_kind": exit_event_kind,
                "exchange_order_id": ex_order_id,
                "client_order_id": ex_leg["client_order_id"],
                "executed_qty": _format_decimal(ex_qty),
                "avg_price": ex_price_str,
            })

        primary_event = entry_event
        primary_qty_str = _format_decimal(entry_qty)
        primary_avg_price = entry_avg_price
    else:
        # Exit-only reconciliation (REDUCE_POSITION, CLOSE_POSITION, or standalone TP/SL fill on existing trade_id)
        if not exit_legs:
            raise BridgeError("TRADE_FILL_NOT_RECONCILED")
        primary_leg = exit_legs[0]
        primary_order_id = primary_leg["exchange_order_id"]
        resolved_trade_id = trade_id or derive_trade_journal_link_id(intent_id, primary_order_id)
        existing = journal.list_events(missing_ok=True)
        if not any(ev["trade_id"] == resolved_trade_id for ev in existing):
            raise BridgeError("TRADE_JOURNAL_BASE_TRADE_REQUIRED")

        for idx, ex_leg in enumerate(exit_legs):
            is_last = idx == len(exit_legs) - 1
            exit_event_kind = (
                "TRADE_CLOSE"
                if (action == TradeAction.CLOSE_POSITION.value and is_last)
                else "TRADE_PARTIAL_CLOSE"
            )
            ex_qty = ex_leg["executed_qty"]
            ex_price_raw = ex_leg["avg_price"]
            ex_price_str = (
                _format_decimal(_parse_positive_decimal(ex_price_raw, field_error="TRADE_JOURNAL_LINK_INVALID"))
                if ex_price_raw is not None
                else None
            )
            ex_order_id = ex_leg["exchange_order_id"]
            ex_role = ex_leg["role"]
            ex_op_event_id = "fill:" + digest([
                "QUANT_TRADE_FILL_LINK_V1",
                intent_id,
                revision,
                ex_order_id,
                ex_role,
                exit_event_kind,
                _format_decimal(ex_qty),
            ])[:48]
            ex_tags = [
                _safe_tag("intent:", intent_id),
                _safe_tag("order:", ex_order_id),
                _safe_tag("role:", ex_role),
                _safe_tag("mode:", mode),
                "trade01_reconciled_fill",
            ]
            ex_base_note = (
                f"intent_id={intent_id} rev={revision} role={ex_role} "
                f"exchange_order_id={ex_order_id} state={ex_leg['status']} mode={mode}"
            )
            ex_note = f"{ex_base_note} | {note}".strip() if (note and idx == 0) else ex_base_note
            ex_event = journal.record_event(
                trade_id=resolved_trade_id,
                event_kind=exit_event_kind,
                operator_id=operator_id,
                operator_event_id=ex_op_event_id,
                symbol=symbol,
                direction=direction,
                reported_venue_ms=reported_venue_ms,
                linkage_type=effective_linkage_type,
                linked_card_id=linked_card_id,
                reconciliation_status=reconciliation_status,
                exchange_fill_verification=exchange_fill_verification,
                entry_price=None,
                exit_price=ex_price_str,
                quantity_base=_format_decimal(ex_qty),
                enforce_position_quantity=True,
                planned_stop_price=planned_stop_price,
                planned_tp_price=planned_tp_price,
                realized_pnl_usdt=ex_leg.get("realized_pnl_usdt") if ex_leg.get("realized_pnl_usdt") is not None else (realized_pnl_usdt if is_last else None),
                fees_usdt=ex_leg.get("fees_usdt") if ex_leg.get("fees_usdt") is not None else (fees_usdt if idx == 0 else None),
                funding_usdt=funding_usdt if idx == 0 else None,
                note=ex_note[:2000],
                tags=ex_tags,
                recorded_wall_ms=recorded_wall_ms,
            )
            emitted_events.append(ex_event)
            exit_events.append(ex_event)
            protective_exit_fills.append({
                "role": ex_role,
                "event_kind": exit_event_kind,
                "exchange_order_id": ex_order_id,
                "client_order_id": ex_leg["client_order_id"],
                "executed_qty": _format_decimal(ex_qty),
                "avg_price": ex_price_str,
            })

        primary_event = emitted_events[0]
        primary_qty_str = _format_decimal(sum((leg["executed_qty"] for leg in exit_legs), Decimal("0")))
        primary_avg_price = _weighted_avg_price(exit_legs)

    return {
        "schema": "QUANT_TRADE_JOURNAL_FILL_LINK_V1",
        "journal_link_id": resolved_trade_id,
        "trade_id": resolved_trade_id,
        "intent_id": intent_id,
        "revision": revision,
        "exchange_order_id": primary_order_id,
        "exchange_order_ids": all_order_ids,
        "numeric_order_ids": numeric_order_ids,
        "state": state,
        "mode": mode,
        "reconciliation_status": reconciliation_status,
        "exchange_fill_verification": exchange_fill_verification,
        "journal_event": primary_event,
        "journal_events": emitted_events,
        "exit_journal_events": exit_events,
        "realized_fill": {
            "symbol": symbol,
            "side": side,
            "direction": direction,
            "event_kind": primary_event["event_kind"],
            "exchange_order_id": primary_order_id,
            "executed_qty": primary_qty_str,
            "avg_price": primary_avg_price,
            "fees_usdt": fees_usdt,
            "realized_pnl_usdt": realized_pnl_usdt,
        },
        "protective_exit_fills": protective_exit_fills,
        # Hypothetical research outcomes remain strictly segregated and read-only.
        "hypothetical_research_outcome": dict(hypothetical_outcome) if hypothetical_outcome is not None else None,
        "blended_with_hypothetical": False,
    }
