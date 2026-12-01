"""Register the pinned S5 tools with the Wave II-B2 review extension."""

from copy import deepcopy
from functools import lru_cache
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import sys

BASE_SHA256 = "74263e758920937277be7e3b69b7119024492948d58b27c6f830dbb9321f19ef"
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


@lru_cache(maxsize=1)
def base_plugin():
    path = Path(__file__).resolve().parents[1] / "quant-s5" / "__init__.py"
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != BASE_SHA256:
        raise ValueError("QUANT_S5_PIN_MISMATCH")
    spec = spec_from_file_location("_quant_s5_daily_use_base", path)
    module = module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        exec(compile(raw, str(path), "exec"), module.__dict__)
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


def register(ctx):
    base = base_plugin()

    class ExtendedRegistry:
        register_hook = staticmethod(ctx.register_hook)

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
