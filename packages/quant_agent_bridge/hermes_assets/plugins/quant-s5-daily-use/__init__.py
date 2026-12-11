"""Register the pinned S5 tools with Wave II-B2 review and opt-in TRADE-01C UX tools."""

import os
import sys
from copy import deepcopy
from functools import lru_cache
from hashlib import sha256
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

BASE_SHA256 = "74263e758920937277be7e3b69b7119024492948d58b27c6f830dbb9321f19ef"
TRADE_TOOLS_ENABLED = False
TRADE_MODE = "DISABLED"
TRADE_PLANNER = None
TRADE_COORDINATOR = None
TRADE_SIGNING_KEY = None
TRADE_TOOLS = frozenset({"quant_trade_draft", "quant_trade_status"})

REVIEW_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["action"],
    "description": "Query uses the captured human message. Writes require its exact QUANT JSON action.",
    "properties": {
        "action": {"enum": ["details", "track", "skip", "intended_action", "manual_journal", "query"]},
        "episode_id": {"type": "string"},
        "symbol": {"type": "string"},
        "note": {"type": "string"},
        "journal_entry_id": {"type": "string"},
        "event_kind": {"enum": ["TRADE_OPEN", "TRADE_NOTE"]},
        "direction": {"enum": ["LONG", "SHORT"]},
    },
}

TRADE_DRAFT_SCHEMA = {
    "name": "quant_trade_draft",
    "description": (
        "Draft and preview a TradeIntentV1 + V4 confirmation card from a paired Owner "
        "natural-language request. NEVER executes or submits an order directly."
    ),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "nl_text": {"type": "string", "maxLength": 2000},
            "source": {"type": "string", "enum": ["NL_DRAFT", "OPPORTUNITY_CARD", "POSITION_CARD", "ORDER_CARD"]},
            "episode_id": {"type": "string"},
            "symbol": {"type": "string"},
            "action": {
                "type": "string",
                "enum": [
                    "OPEN_POSITION",
                    "ADD_POSITION",
                    "REDUCE_POSITION",
                    "CLOSE_POSITION",
                    "AMEND_ORDER",
                    "CANCEL_ORDER",
                    "SET_TP_SL",
                    "REPLACE_TP_SL",
                ],
            },
            "side": {"type": "string", "enum": ["BUY", "SELL"]},
            "order_type": {"type": "string", "enum": ["LIMIT", "MARKET"]},
            "quantity": {"type": "string"},
            "price": {"type": "string"},
            "tp_targets": {"type": "array", "items": {"type": "string"}, "maxItems": 5},
            "sl_price": {"type": "string"},
            "account_scope": {"type": "string"},
            "revision": {"type": "integer", "minimum": 1},
            "intent_id": {"type": "string"},
        },
    },
}

TRADE_STATUS_SCHEMA = {
    "name": "quant_trade_status",
    "description": (
        "Read-only status lookup for drafted or coordinator-tracked trade intents. "
        "Distinguishes ACKNOWLEDGED from FILLED and never executes or mutates orders."
    ),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "intent_id": {"type": "string"},
            "symbol": {"type": "string"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
        },
    },
}


class _VerifiedPluginLoader(SourceFileLoader):
    def __init__(self, name, path, source):
        super().__init__(name, path)
        self.code = self.source_to_code(source, path)

    def get_code(self, fullname):
        return self.code


@lru_cache(maxsize=1)
def base_plugin():
    path = Path(__file__).resolve().parents[1] / "quant-s5" / "__init__.py"
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != BASE_SHA256:
        raise ValueError("QUANT_S5_PIN_MISMATCH")
    name = "_quant_s5_daily_use_base"
    loader = _VerifiedPluginLoader(name, str(path), raw)
    spec = spec_from_file_location(name, path, loader=loader)
    module = module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        loader.exec_module(module)
    except BaseException:
        del sys.modules[spec.name]
        raise
    return module


def _review(base, args):
    from quant_agent_bridge.feishu_interaction import FeishuInteraction
    from quant_agent_bridge.manual_journal import ManualTradeJournal
    from quant_agent_bridge.opportunity_watchlist import WATCHLIST_DB, OpportunityWatchlist
    from quant_agent_bridge.trade_memory import TRADE_MEMORY_DB, TradeMemory

    origin, text = base.verified_turn()
    base.authorize(origin, base.POLICY)
    if set(args) != {"kind", "review"}:
        raise base.BridgeError("INVALID_ARGUMENT")
    root = base.radar_state_path(base.STATE)
    facade = base.product_facade(base.STATE)
    interaction = FeishuInteraction(
        policy=base.POLICY,
        facade=facade,
        watchlist=OpportunityWatchlist(root / WATCHLIST_DB),
        journal=ManualTradeJournal(base.STATE, decision_db_path=facade.reader.path),
        memory=TradeMemory(root / TRADE_MEMORY_DB),
        market_context=lambda **selectors: base._stage8_facade(facade=facade).market_context(
            {key: value for key, value in selectors.items() if value is not None},
        ),
    )
    return interaction.handle(origin, args["review"], human_text=text)


def _trade_draft(base, args):
    from quant_agent_bridge.trade_drafting import draft_trade_intent

    origin, text = base.verified_turn()
    base.authorize(origin, base.POLICY)
    if not isinstance(args, dict):
        raise base.BridgeError("TRADE_DRAFT_INVALID")
    payload = dict(args)
    if "nl_text" not in payload and "text" not in payload and "symbol" not in payload:
        payload["nl_text"] = text
    root = base.radar_state_path(base.STATE)
    return draft_trade_intent(
        origin,
        payload,
        policy=base.POLICY,
        state_dir=root,
        planner=TRADE_PLANNER,
        trade_mode=TRADE_MODE,
        signing_key=TRADE_SIGNING_KEY,
    )


def _trade_status(base, args):
    from quant_agent_bridge.trade_drafting import query_trade_status

    origin, _ = base.verified_turn()
    base.authorize(origin, base.POLICY)
    if args is not None and not isinstance(args, dict):
        raise base.BridgeError("TRADE_STATUS_INVALID")
    root = base.radar_state_path(base.STATE)
    return query_trade_status(
        origin,
        args or {},
        policy=base.POLICY,
        state_dir=root,
        coordinator=TRADE_COORDINATOR,
        trade_mode=TRADE_MODE,
    )


def _guard_home_tools_with_trade(base):
    def guard(tool_name, **kwargs):
        if tool_name in TRADE_TOOLS:
            return None
        return base.guard_home_tools(tool_name, **kwargs)

    return guard


def register_trade_tools(ctx):
    """Opt-in helper registering quant_trade_draft and quant_trade_status on ctx."""
    base = base_plugin()
    ctx.register_tool(
        name="quant_trade_draft",
        toolset=base.TOOLSET,
        schema=deepcopy(TRADE_DRAFT_SCHEMA),
        handler=lambda args: base.response(lambda req: _trade_draft(base, req), args),
    )
    ctx.register_tool(
        name="quant_trade_status",
        toolset=base.TOOLSET,
        schema=deepcopy(TRADE_STATUS_SCHEMA),
        handler=lambda args: base.response(lambda req: _trade_status(base, req), args),
    )


def register(ctx, *, enable_trade_tools: bool | None = None):
    base = base_plugin()
    include_trade = (
        enable_trade_tools
        if enable_trade_tools is not None
        else (TRADE_TOOLS_ENABLED or os.environ.get("QUANT_TRADE_UX_TOOLS") == "1")
    )
    if type(include_trade) is not bool:
        raise ValueError("QUANT_TRADE_TOOLS_FLAG_INVALID")

    trade_guard = _guard_home_tools_with_trade(base) if include_trade else None

    class ExtendedRegistry:
        @staticmethod
        def register_hook(name, handler):
            if include_trade and name == "pre_tool_call":
                ctx.register_hook(name, trade_guard)
                return
            ctx.register_hook(name, handler)

        @staticmethod
        def register_tool(*, name, toolset, schema, handler):
            if name != "quant_query":
                ctx.register_tool(name=name, toolset=toolset, schema=schema, handler=handler)
                return

            extended = deepcopy(schema)
            extended["description"] += " Use daily_use for authenticated Feishu review."
            properties = extended["parameters"]["properties"]
            properties["kind"]["enum"].append("daily_use")
            properties["review"] = deepcopy(REVIEW_SCHEMA)

            def query(args):
                if isinstance(args, dict) and args.get("kind") == "daily_use":
                    return base.response(lambda selectors: _review(base, selectors), args)
                return handler(args)

            ctx.register_tool(name=name, toolset=toolset, schema=extended, handler=query)

    base.register(ExtendedRegistry())
    if include_trade:
        register_trade_tools(ctx)
