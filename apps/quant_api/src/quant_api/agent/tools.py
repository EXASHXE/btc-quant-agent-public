"""Exactly 6 fixed-schema, strategy-agnostic Option C-Lite AI tools.

Zero shell, filesystem, raw SQL, or secret access. All journal notes and personal
memories are explicitly fenced as untrusted data. draft_trade_plan is strictly
draft-only (TRADE_MODE=DISABLED) and NEVER submits orders or promotes WATCH/NO_SETUP
to EXECUTABLE.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from pydantic import Field, StrictStr, ValidationError

from ..auth import AuthError
from ..config import Config
from ..preview import trade_preview
from ..readers import attribution as attribution_reader
from ..readers import market as market_reader
from ..readers import opportunities as opportunities_reader
from ..readers import risk as risk_reader
from ..schemas import Preview, StrictModel, envelope, wire
from ..terminal_store import TerminalStore
from .fencing import fence_untrusted_text
from .memory import StructuredMemory, compute_regime_aggregates


def _fence_nested_untrusted(value: Any, *, source: str) -> Any:
    """Recursively fence any string values inside nested episode working context dicts/lists."""
    if isinstance(value, str):
        return fence_untrusted_text(value, source=source)
    if isinstance(value, dict):
        return {
            k: (
                v
                if k in ("episode_id", "revision", "symbol", "updated_ms", "expires_ms")
                else _fence_nested_untrusted(v, source=f"{source}.{k}")
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_fence_nested_untrusted(item, source=source) for item in value]
    return value

TOOL_NAMES: tuple[str, ...] = (
    "get_market_context",
    "get_opportunities",
    "get_risk_summary",
    "get_journal_summary",
    "get_scorecard",
    "draft_trade_plan",
)


class GetMarketContextArgs(StrictModel):
    symbol: str | None = Field(default=None, pattern=r"^[A-Z0-9]{2,20}USDT$")


class GetOpportunitiesArgs(StrictModel):
    symbol: str | None = Field(default=None, pattern=r"^[A-Z0-9]{2,20}USDT$")
    episode_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.:-]{1,128}$")
    include_shadow: bool = True


class GetRiskSummaryArgs(StrictModel):
    pass


class GetJournalSummaryArgs(StrictModel):
    symbol: str | None = Field(default=None, pattern=r"^[A-Z0-9]{2,20}USDT$")
    episode_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.:-]{1,128}$")
    keywords: StrictStr = Field(default="", max_length=200)
    limit: int = Field(default=20, ge=1, le=50)


class GetScorecardArgs(StrictModel):
    strategy_id: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]{2,63}$")
    symbol: str | None = Field(default=None, pattern=r"^[A-Z0-9]{2,20}USDT$")
    include_shadow: bool = True


class DraftTradePlanArgs(Preview):
    """Draft-only preview schema supporting optional TP and dynamic exit policies."""

    source_episode_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.:-]{1,128}$")


TOOL_SPECS: tuple[tuple[str, str, type[StrictModel]], ...] = (
    (
        "get_market_context",
        "Read verified multi-symbol market panorama and deterministic rolling 7d/30d regime aggregates.",
        GetMarketContextArgs,
    ),
    (
        "get_opportunities",
        "Read strategy-agnostic active opportunities across eligible and Shadow V2 lanes with exit_policy, execution_hint, filter_meta, and observation_mode.",
        GetOpportunitiesArgs,
    ),
    (
        "get_risk_summary",
        "Read sanitized Layer 2 account risk summary, account_state, active risk locks, UTC daily-loss headroom, Fixed-R budget, off-universe positions, and Algo/Normal protection coverage (requires private_read scope).",
        GetRiskSummaryArgs,
    ),
    (
        "get_journal_summary",
        "Read fenced manual trade journal entries and Owner-approved personal trade memories (strictly untrusted passive data; zero autonomous writes).",
        GetJournalSummaryArgs,
    ),
    (
        "get_scorecard",
        "Read prospective scorecard baseline vs V2 Shadow lane comparison and execution_lift status.",
        GetScorecardArgs,
    ),
    (
        "draft_trade_plan",
        "Compute a deterministic draft-only trade preview (optional TP / dynamic exit_policy supported; TRADE_MODE=DISABLED; never submits orders or promotes WATCH/NO_SETUP to EXECUTABLE).",
        DraftTradePlanArgs,
    ),
)

assert len(TOOL_SPECS) == 6 and tuple(name for name, _, _ in TOOL_SPECS) == TOOL_NAMES


class ToolBox:
    """Single source of truth for the 6 fixed-schema AI tools (used by HTTP loop and MCP server)."""

    def __init__(
        self,
        config: Config,
        store: TerminalStore,
        now: Callable[[], int],
    ) -> None:
        self.config = config
        self.store = store
        self.now = now
        self.memory = StructuredMemory(store)
        self._schemas = {name: model for name, _, model in TOOL_SPECS}

    @staticmethod
    def tool_definitions() -> list[dict[str, Any]]:
        return [
            {
                "name": name,
                "description": description,
                "input_schema": model.model_json_schema(),
            }
            for name, description, model in TOOL_SPECS
        ]

    def invoke(
        self,
        name: str,
        arguments: dict[str, Any] | None,
        *,
        scopes: frozenset[str],
    ) -> dict[str, Any]:
        if name not in self._schemas:
            raise ValueError(f"UNKNOWN_TOOL:{name}")
        raw_args = arguments if isinstance(arguments, dict) else {}
        try:
            parsed = self._schemas[name].model_validate(raw_args)
        except ValidationError:
            raise ValueError(f"INVALID_TOOL_ARGS:{name}") from None

        now_ms = self.now()
        if name == "get_market_context":
            return self._get_market_context(parsed, now_ms)
        if name == "get_opportunities":
            return self._get_opportunities(parsed, now_ms, scopes)
        if name == "get_risk_summary":
            return self._get_risk_summary(now_ms, scopes)
        if name == "get_journal_summary":
            return self._get_journal_summary(parsed, now_ms, scopes)
        if name == "get_scorecard":
            return self._get_scorecard(parsed, now_ms)
        if name == "draft_trade_plan":
            return self._draft_trade_plan(parsed, now_ms, scopes)
        raise ValueError(f"UNKNOWN_TOOL:{name}")

    def _get_market_context(self, args: GetMarketContextArgs, now_ms: int) -> dict[str, Any]:
        pano = market_reader.panorama(self.config, now_ms)
        syms = (args.symbol,) if args.symbol else self.config.symbols
        if args.symbol:
            pano = dict(pano)
            pano["symbols"] = [s for s in pano.get("symbols", []) if s.get("symbol") == args.symbol]
        regimes_7_30d = compute_regime_aggregates(self.config, now_ms, symbols=syms)
        return wire({**pano, "rolling_regime_aggregates": regimes_7_30d})

    def _get_opportunities(
        self, args: GetOpportunitiesArgs, now_ms: int, scopes: frozenset[str]
    ) -> dict[str, Any]:
        private = "private_read" in scopes
        if args.episode_id:
            resp = opportunities_reader.opportunities(
                self.config, now_ms, args.episode_id, private=private
            )
            opp = resp.get("opportunity")
            if opp is not None and not args.include_shadow and opp.get("observation_mode") != "ELIGIBLE":
                resp = dict(resp)
                resp["opportunity"] = None
            return wire(resp)
        resp = dict(opportunities_reader.opportunities(self.config, now_ms))
        items = list(resp.get("opportunities", []))
        if args.symbol:
            items = [i for i in items if i.get("symbol") == args.symbol]
        if not args.include_shadow:
            items = [i for i in items if i.get("observation_mode") == "ELIGIBLE"]
        resp["opportunities"] = items
        return wire(resp)

    def _get_risk_summary(self, now_ms: int, scopes: frozenset[str]) -> dict[str, Any]:
        if "private_read" not in scopes:
            return envelope(
                ["account_context"],
                status="UNAVAILABLE",
                reason="PRIVATE_READ_REQUIRED",
                account=None,
                positions=None,
                fixed_r=None,
                account_state="HALTED",
                active_risk_locks=[],
                daily_loss_utilization={"status": "UNAVAILABLE", "used_pct": None, "limit_pct": None},
            )
        return wire(risk_reader.risk(self.config, now_ms))

    def _get_journal_summary(
        self, args: GetJournalSummaryArgs, now_ms: int, scopes: frozenset[str]
    ) -> dict[str, Any]:
        private = "private_read" in scopes
        if private:
            mj_status, manual_entries = attribution_reader._read_manual_journal(
                self.config,
                symbol=args.symbol,
                episode_id=args.episode_id,
                limit=args.limit,
                fenced=True,
            )
            memories = self.memory.retrieve_personal_memory(
                now_ms=now_ms,
                keywords=args.keywords,
                symbol=args.symbol,
                limit=min(args.limit, 20),
                fenced=True,
            )
            raw_ep_ctx = (
                self.memory.get_episode_context(episode_id=args.episode_id, now_ms=now_ms)
                if args.episode_id
                else None
            )
            ep_ctx = _fence_nested_untrusted(raw_ep_ctx, source="episode_context") if raw_ep_ctx else None
        else:
            mj_status, manual_entries = "UNAVAILABLE", []
            memories = []
            ep_ctx = None

        return envelope(
            ["manual_trade_journal", "terminal_app"],
            now_ms if (mj_status == "AVAILABLE" or memories or ep_ctx) else None,
            status="AVAILABLE" if (mj_status == "AVAILABLE" or memories or ep_ctx) else "UNAVAILABLE",
            manual_journal_status=mj_status if private else "PRIVATE_READ_REQUIRED",
            personal_memory_status="AVAILABLE" if private else "PRIVATE_READ_REQUIRED",
            manual_entries=manual_entries,
            personal_memories=memories,
            episode_working_context=ep_ctx,
            untrusted_data_fenced=True,
        )

    def _get_scorecard(self, args: GetScorecardArgs, now_ms: int) -> dict[str, Any]:
        return wire(
            attribution_reader.scorecard_summary(
                self.config,
                now_ms,
                symbol=args.symbol,
                strategy_id=args.strategy_id,
                include_shadow=args.include_shadow,
            )
        )

    def _draft_trade_plan(
        self, args: DraftTradePlanArgs, now_ms: int, scopes: frozenset[str]
    ) -> dict[str, Any]:
        source_status: str | None = None
        source_mode: str | None = None
        if args.source_episode_id:
            detail = opportunities_reader.opportunities(self.config, now_ms, args.source_episode_id)
            opp = detail.get("opportunity")
            if opp is not None:
                source_status = opp.get("market_status")
                source_mode = opp.get("observation_mode")

        preview_data = args.model_dump(exclude={"source_episode_id"})
        preview_payload = Preview.model_validate(preview_data)
        try:
            result = dict(trade_preview(self.config, now_ms, preview_payload, scopes))
        except AuthError as exc:
            result = envelope(
                ["client_preview"],
                now_ms,
                status="UNAVAILABLE",
                valid=False,
                rejection_reasons=[exc.reason],
                legs=[],
                plan_sha256=None,
                estimated_fee=None,
                estimated_net_rr=None,
                trade_mode="DISABLED",
            )

        # Hard invariant: AI draft_trade_plan NEVER submits orders and NEVER promotes
        # WATCH / NO_SETUP / SHADOW_OBSERVATION opportunities to EXECUTABLE.
        result["draft_only"] = True
        result["advisory_only"] = True
        result["can_execute"] = False
        result["trade_mode"] = "DISABLED"
        result["source_episode_id"] = args.source_episode_id
        result["source_market_status"] = source_status
        result["source_observation_mode"] = source_mode
        result["promotion_allowed"] = False
        if source_status in ("WATCH", "NO_SETUP", "INVALID", "EXPIRED") or (
            source_mode == "SHADOW_OBSERVATION"
        ):
            result["effective_advisory_status"] = source_status or "WATCH"
        return wire(result)
