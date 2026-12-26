"""Pure-stdlib checkpoint serialization, F7 profile binding, funding validation, and ledger JSONL I/O."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

from ..execution_kernel import (
    TERMINAL_ORDER_STATES,
    ZERO,
    EffectiveFilterSpec,
    ExecutionEventLedger,
    ExecutionSafetyEngine,
    ExecutionSinkKind,
    FillEvent,
    FundingEvent,
    IntentEvent,
    MarkoutEvent,
    ObservedAccountSnapshot,
    ObservedOrderSnapshot,
    OrderEvent,
    ReconciliationEvent,
    RiskStateEvent,
    SafetyEngineConfig,
    canonical_json,
    parse_decimal,
)
from ..manifest_loader import LoadedPortfolioPlugin
from ..portfolio_v2 import (
    DEFAULT_MAX_GROSS_LEVERAGE,
    DEFAULT_MAX_LEG_LEVERAGE,
    HOLD_STRATEGY_IDS,
    PORTFOLIO_STATE_SYMBOL,
    ExecutionProfileSpecV2,
    PortfolioPluginV2,
)
from ..strategy_contracts import (
    StrategyContractError,
    canonical_encode,
    canonical_sha256,
    require_contract,
)
from ..strategy_v2 import (
    StrategyStateV2,
    format_canonical_decimal,
    parse_strict_decimal,
)
from .models import (
    _MAX_RECENT_SUPPRESSED,
    DEFAULT_REBALANCE_IMPACT_BPS,
    REBALANCER_CHECKPOINT_KIND,
    REBALANCER_CHECKPOINT_SCHEMA,
    _DailyStats,
    build_portfolio_safety_config,
)
from .venues import RebalanceVenueAdapter, SimulatedTakerVenue

REBALANCER_PAIR_SCHEMA = "QUANT_PORTFOLIO_REBALANCER_PAIR_V1"


def _checkpoint_pair_path(checkpoint_path: Path) -> Path:
    return checkpoint_path.with_name(checkpoint_path.name + ".pair.json")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _ledger_event_counts(ledger: ExecutionEventLedger) -> dict[str, int]:
    return {
        "intent_events": len(ledger.intent_events),
        "order_events": len(ledger.order_events),
        "fill_events": len(ledger.fill_events),
        "markout_events": len(ledger.markout_events),
        "funding_events": len(ledger.funding_events),
        "reconciliation_events": len(ledger.reconciliation_events),
        "risk_state_events": len(ledger.risk_state_events),
    }


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(text, encoding="utf-8")
    try:
        tmp_path.replace(path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _verify_checkpoint_ledger_binding(
    *,
    checkpoint_path: Path,
    raw: Mapping[str, Any],
    rebalancer: Any,
) -> None:
    """Fail closed if checkpoint JSON and restored JSONL ledger belong to different generations."""
    pair_path = _checkpoint_pair_path(checkpoint_path)
    if pair_path.exists():
        try:
            pair = json.loads(pair_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            raise StrategyContractError(
                "CHECKPOINT_LEDGER_MISMATCH",
                f"unreadable pair binding sidecar {pair_path}: {exc}",
            ) from exc
        if not isinstance(pair, Mapping) or pair.get("schema_version") != REBALANCER_PAIR_SCHEMA:
            raise StrategyContractError(
                "CHECKPOINT_LEDGER_MISMATCH",
                f"invalid pair binding schema in {pair_path}",
            )
        actual_ckpt_sha = _sha256_text(canonical_encode(raw))
        actual_ledger_sha = _sha256_text(serialize_ledger_to_jsonl(rebalancer.engine.ledger))
        actual_counts = _ledger_event_counts(rebalancer.engine.ledger)
        if (
            pair.get("checkpoint_sha256") != actual_ckpt_sha
            or pair.get("ledger_canonical_sha256") != actual_ledger_sha
            or pair.get("ledger_event_counts") != actual_counts
            or pair.get("cycle_count") != raw.get("cycle_count")
            or pair.get("child_seq") != raw.get("child_seq")
            or pair.get("last_decision_ms") != raw.get("last_decision_ms")
            or pair.get("state_sha256") != raw.get("state_sha256")
            or rebalancer.engine.ledger.discarded_torn_records != 0
        ):
            raise StrategyContractError(
                "CHECKPOINT_LEDGER_MISMATCH",
                f"checkpoint/ledger pair digest mismatch for {checkpoint_path.name}",
            )

    # Intrinsic cross-check (also protects legacy checkpoints without a pair sidecar).
    raw_child_seq = raw.get("child_seq")
    if raw_child_seq is not None:
        max_order_seq = max((o.child_seq for o in rebalancer.engine.orders.values()), default=0)
        if max_order_seq > int(raw_child_seq):
            raise StrategyContractError(
                "CHECKPOINT_LEDGER_MISMATCH",
                f"ledger order child_seq={max_order_seq} exceeds checkpoint child_seq={raw_child_seq}",
            )

    if "active_stops" in raw:
        raw_stops = raw.get("active_stops")
        if not isinstance(raw_stops, Mapping):
            raise StrategyContractError(
                "CHECKPOINT_LEDGER_MISMATCH", "invalid active_stops mapping"
            )
        expected_stops: dict[str, dict[str, Any]] = {}
        for sym in sorted(rebalancer.engine.positions):
            if rebalancer.engine.positions[sym] == ZERO:
                continue
            cid = rebalancer._active_stop_order_id(sym)
            if cid is not None:
                o = rebalancer.engine.orders[cid]
                expected_stops[sym] = {
                    "client_order_id": cid,
                    "stop_px": format_canonical_decimal(o.stop_px),
                    "qty": format_canonical_decimal(o.remaining_qty),
                }
        if dict(raw_stops) != expected_stops:
            raise StrategyContractError(
                "CHECKPOINT_LEDGER_MISMATCH",
                "checkpoint active_stops do not match restored ledger state",
            )

    raw_avg = raw.get("avg_entry_px")
    if isinstance(raw_avg, Mapping):
        for sym in raw_avg:
            if rebalancer.engine.positions.get(str(sym), ZERO) == ZERO:
                raise StrategyContractError(
                    "CHECKPOINT_LEDGER_MISMATCH",
                    f"checkpoint avg_entry_px references flat ledger symbol {sym}",
                )

    raw_pending = raw.get("pending_cancel_stop_ids")
    if isinstance(raw_pending, Mapping):
        for sym, raw_cids in raw_pending.items():
            if isinstance(raw_cids, Sequence) and not isinstance(raw_cids, (str, bytes)):
                for cid in raw_cids:
                    if str(cid) not in rebalancer.engine.orders:
                        raise StrategyContractError(
                            "CHECKPOINT_LEDGER_MISMATCH",
                            f"checkpoint pending_cancel_stop_id {cid} missing from ledger for {sym}",
                        )


def _validate_funding_records(
    funding: Sequence[tuple[int, str, Decimal, Decimal]],
    decision_ms: int,
) -> list[tuple[int, str, Decimal, Decimal]]:
    """Validate causal funding settlement records fail-closed before any state mutation (F6)."""
    validated_funding: list[tuple[int, str, Decimal, Decimal]] = []
    for entry in funding:
        require_contract(len(entry) == 4, "INVALID_FUNDING_RECORD")
        f_ms_raw, f_sym, f_rate, f_mark = entry
        if type(f_ms_raw) is not int or f_ms_raw < 0 or f_ms_raw > decision_ms:
            raise StrategyContractError(
                "FUTURE_FUNDING_SETTLEMENT",
                f"symbol={f_sym} funding_ms={f_ms_raw} decision_ms={decision_ms}",
            )
        f_rate_d = parse_strict_decimal(f_rate, "funding_rate")
        f_mark_d = parse_strict_decimal(f_mark, "funding_mark", positive=True)
        assert f_rate_d is not None and f_mark_d is not None
        validated_funding.append((f_ms_raw, str(f_sym), f_rate_d, f_mark_d))
    validated_funding.sort(key=lambda item: (item[0], item[1]))
    return validated_funding


def build_rebalancer_checkpoint(rebalancer: Any) -> dict[str, Any]:
    """Build JSON-canonical restart-safe checkpoint including StrategyStateV2 & F7 profile."""
    active_stops: dict[str, dict[str, Any]] = {}
    for sym in sorted(rebalancer.engine.positions):
        if rebalancer.engine.positions[sym] == ZERO:
            continue
        cid = rebalancer._active_stop_order_id(sym)
        if cid is not None:
            o = rebalancer.engine.orders[cid]
            active_stops[sym] = {
                "client_order_id": cid,
                "stop_px": format_canonical_decimal(o.stop_px),
                "qty": format_canonical_decimal(o.remaining_qty),
            }
    eff_prof_dict = rebalancer.profile.to_canonical_dict()
    eff_prof_sha = canonical_sha256(eff_prof_dict)
    cached_json_fn = getattr(rebalancer, "_cached_state_json", None)
    cached_sha_fn = getattr(rebalancer, "_cached_state_sha256", None)
    state_json = (
        cached_json_fn()
        if callable(cached_json_fn)
        else (rebalancer.state.to_json() if rebalancer.state is not None else None)
    )
    state_sha = (
        cached_sha_fn()
        if callable(cached_sha_fn)
        else (rebalancer.state.state_sha256 if rebalancer.state is not None else None)
    )
    return {
        "kind": REBALANCER_CHECKPOINT_KIND,
        "schema_version": REBALANCER_CHECKPOINT_SCHEMA,
        "strategy_id": rebalancer.manifest.strategy_id,
        "strategy_version": rebalancer.manifest.strategy_version,
        "spec_sha256": rebalancer.manifest.spec_sha256,
        "artifact_sha256": rebalancer.manifest.artifact_sha256,
        "initial_cash_usdt": format_canonical_decimal(rebalancer.engine.config.initial_cash),
        "manifest": rebalancer.manifest.to_canonical_dict(),
        "effective_execution_profile": eff_prof_dict,
        "effective_execution_profile_sha256": eff_prof_sha,
        "avg_entry_px": {
            s: format_canonical_decimal(p) for s, p in sorted(rebalancer._avg_entry_px.items())
        },
        "pending_cancel_stop_ids": {
            s: list(cids)
            for s, cids in sorted(rebalancer.pending_cancel_stop_ids.items())
            if cids
        },
        "state_json": state_json,
        "state_sha256": state_sha,
        "last_decision_ms": rebalancer.last_decision_ms,
        "child_seq": rebalancer.child_seq,
        "cycle_count": rebalancer.cycle_count,
        "active_stops": active_stops,
        "latest_decision": rebalancer.latest_decision,
        "latest_marks": {
            s: format_canonical_decimal(p) for s, p in sorted(rebalancer.latest_marks.items())
        },
        "suppressed_counts": dict(sorted(rebalancer.suppressed_counts.items())),
        "recent_suppressed": list(rebalancer.recent_suppressed[-_MAX_RECENT_SUPPRESSED:]),
        "daily_stats": {
            str(day): stats.to_dict() for day, stats in sorted(rebalancer.daily_stats.items())
        },
    }


def restore_rebalancer_checkpoint(
    rebalancer: Any,
    data: Mapping[str, Any],
    *,
    execution_profile: ExecutionProfileSpecV2 | None = None,
) -> None:
    """Restore checkpoint fail-closed, verifying manifest hashes, F7 execution profile, and state."""
    require_contract(isinstance(data, Mapping), "INVALID_REBALANCER_CHECKPOINT")
    require_contract(
        data.get("kind") == REBALANCER_CHECKPOINT_KIND
        and data.get("schema_version") == REBALANCER_CHECKPOINT_SCHEMA,
        "INVALID_REBALANCER_CHECKPOINT_SCHEMA",
    )
    require_contract(
        data.get("spec_sha256") == rebalancer.manifest.spec_sha256
        and data.get("artifact_sha256") == rebalancer.manifest.artifact_sha256
        and data.get("strategy_id") == rebalancer.manifest.strategy_id,
        "REBALANCER_MANIFEST_MISMATCH",
    )

    # F7: Restore & verify effective execution profile overrides across restart.
    caller_override = (
        execution_profile
        if execution_profile is not None
        else rebalancer._explicit_execution_profile
    )
    raw_eff_prof = data.get("effective_execution_profile")
    if raw_eff_prof is not None:
        ckpt_profile = ExecutionProfileSpecV2.from_mapping(raw_eff_prof)
        expected_prof_sha = canonical_sha256(ckpt_profile.to_canonical_dict())
        raw_prof_sha = data.get("effective_execution_profile_sha256")
        if raw_prof_sha is not None and raw_prof_sha != expected_prof_sha:
            raise StrategyContractError(
                "CHECKPOINT_EXECUTION_PROFILE_MISMATCH",
                f"expected_sha={expected_prof_sha}!=actual_sha={raw_prof_sha}",
            )
        require_contract(
            ckpt_profile.max_gross_leverage <= DEFAULT_MAX_GROSS_LEVERAGE,
            "GROSS_LEVERAGE_CAP_BREACH",
            str(ckpt_profile.max_gross_leverage),
        )
        require_contract(
            ckpt_profile.max_leg_leverage <= DEFAULT_MAX_LEG_LEVERAGE,
            "LEG_LEVERAGE_CAP_BREACH",
            str(ckpt_profile.max_leg_leverage),
        )
        if caller_override is not None:
            if caller_override != ckpt_profile:
                raise StrategyContractError(
                    "CHECKPOINT_EXECUTION_PROFILE_MISMATCH",
                    f"override_sha={canonical_sha256(caller_override.to_canonical_dict())[:12]}"
                    f"!=checkpoint_sha={expected_prof_sha[:12]}",
                )
            rebalancer.profile = caller_override
        else:
            rebalancer.profile = ckpt_profile

    raw_state = data.get("state_json")
    clear_memo_fn = getattr(rebalancer, "_clear_state_memo", None)
    if callable(clear_memo_fn):
        clear_memo_fn()
    if raw_state is not None:
        restored_state = StrategyStateV2.from_json(
            raw_state, expected_sha256=data.get("state_sha256")
        )
        require_contract(
            restored_state.symbol == PORTFOLIO_STATE_SYMBOL
            and restored_state.spec_sha256 == rebalancer.manifest.spec_sha256,
            "PORTFOLIO_STATE_IDENTITY_MISMATCH",
        )
        rebalancer.state = restored_state
    else:
        rebalancer.state = None

    rebalancer.last_decision_ms = data.get("last_decision_ms")
    max_order_seq = max((o.child_seq for o in rebalancer.engine.orders.values()), default=0)
    rebalancer.child_seq = max(int(data.get("child_seq", 0)), max_order_seq)
    rebalancer.cycle_count = int(data.get("cycle_count", 0))
    rebalancer.latest_decision = (
        dict(data["latest_decision"]) if isinstance(data.get("latest_decision"), Mapping) else None
    )
    rebalancer.latest_marks = {
        str(s): parse_decimal(p, name=f"latest_marks[{s}]")
        for s, p in (data.get("latest_marks") or {}).items()
    }
    rebalancer.engine.last_marks.update(rebalancer.latest_marks)
    rebalancer.suppressed_counts = {
        str(s): int(c) for s, c in (data.get("suppressed_counts") or {}).items()
    }
    rebalancer.recent_suppressed = list(data.get("recent_suppressed") or [])
    rebalancer.daily_stats = {
        int(day): _DailyStats.from_dict(stats)
        for day, stats in (data.get("daily_stats") or {}).items()
    }
    rebalancer._active_stop_px = {}
    for sym, info in (data.get("active_stops") or {}).items():
        if isinstance(info, Mapping) and info.get("stop_px") is not None:
            rebalancer._active_stop_px[str(sym)] = parse_decimal(
                info["stop_px"], name=f"active_stops[{sym}]"
            )
    rebalancer._avg_entry_px = {
        str(sym): parse_decimal(px, name=f"avg_entry_px[{sym}]")
        for sym, px in (data.get("avg_entry_px") or {}).items()
        if px is not None
    }
    rebalancer._reconcile_avg_entry_px_from_engine()

    rebalancer.pending_cancel_stop_ids = {}
    for sym, raw_cids in (data.get("pending_cancel_stop_ids") or {}).items():
        if isinstance(raw_cids, Sequence) and not isinstance(raw_cids, (str, bytes)):
            live_cids = [
                str(cid)
                for cid in raw_cids
                if (o := rebalancer.engine.orders.get(str(cid))) is not None
                and o.state not in TERMINAL_ORDER_STATES
            ]
            if live_cids:
                rebalancer.pending_cancel_stop_ids[str(sym)] = live_cids

    if rebalancer._owns_venue and isinstance(rebalancer.venue, SimulatedTakerVenue):
        rebalancer.venue.sync_from_engine(rebalancer.engine)


def save_rebalancer_checkpoint(
    rebalancer: Any,
    checkpoint_path: Path,
    *,
    ledger_jsonl_path: Path | None = None,
) -> None:
    """Atomically persist checkpoint JSON (and optional JSONL ledger snapshot) with pair binding."""
    ckpt_path = Path(checkpoint_path)
    ckpt_dict = rebalancer.checkpoint()
    ckpt_text = canonical_encode(ckpt_dict)
    ledger_text = serialize_ledger_to_jsonl(rebalancer.engine.ledger)
    pair_doc = {
        "schema_version": REBALANCER_PAIR_SCHEMA,
        "checkpoint_sha256": _sha256_text(ckpt_text),
        "ledger_canonical_sha256": _sha256_text(ledger_text),
        "ledger_event_counts": _ledger_event_counts(rebalancer.engine.ledger),
        "cycle_count": int(ckpt_dict["cycle_count"]),
        "child_seq": int(ckpt_dict["child_seq"]),
        "last_decision_ms": ckpt_dict["last_decision_ms"],
        "state_sha256": ckpt_dict["state_sha256"],
    }

    # Write-ahead pair binding FIRST so any interruption during ledger or checkpoint replacement
    # leaves an uncommitted mismatch that restore_from_files rejects fail-closed.
    _atomic_write_text(_checkpoint_pair_path(ckpt_path), canonical_encode(pair_doc))
    if ledger_jsonl_path is not None:
        l_path = Path(ledger_jsonl_path)
        if (
            rebalancer.engine.ledger._jsonl_path is None
            or l_path.resolve() != rebalancer.engine.ledger._jsonl_path.resolve()
        ):
            _atomic_write_text(l_path, ledger_text)
    _atomic_write_text(ckpt_path, ckpt_text)


def restore_rebalancer_from_files(
    rebalancer_cls: type[Any],
    loaded: LoadedPortfolioPlugin | PortfolioPluginV2,
    *,
    checkpoint_path: Path,
    ledger_jsonl_path: Path,
    config: SafetyEngineConfig | None = None,
    venue: RebalanceVenueAdapter | None = None,
    filter_resolver: Callable[[str, int], EffectiveFilterSpec | None] | None = None,
    execution_profile: ExecutionProfileSpecV2 | None = None,
    impact_bps: Decimal = DEFAULT_REBALANCE_IMPACT_BPS,
) -> Any:
    """Restore engine from JSONL ledger + checkpoint JSON ready for EXEC-08 recovery."""
    manifest = loaded.manifest if isinstance(loaded, LoadedPortfolioPlugin) else loaded.manifest_v2
    require_contract(
        manifest.strategy_id not in HOLD_STRATEGY_IDS,
        "STRATEGY_ON_HOLD",
        manifest.strategy_id,
    )
    ckpt_path = Path(checkpoint_path)
    raw = json.loads(ckpt_path.read_text(encoding="utf-8"))
    require_contract(isinstance(raw, Mapping), "INVALID_REBALANCER_CHECKPOINT")
    init_cash = parse_decimal(raw.get("initial_cash_usdt", "500"), name="initial_cash_usdt")
    eng_cfg = config or build_portfolio_safety_config(
        manifest,
        run_id=f"v4-{manifest.strategy_id}-{manifest.spec_sha256[:8]}",
        sink=ExecutionSinkKind.SYNTHETIC_LIVE,
        initial_cash=init_cash,
    )
    engine = ExecutionSafetyEngine.restore_from_jsonl(eng_cfg, Path(ledger_jsonl_path))
    sync_engine_event_counter(engine)
    rebalancer = rebalancer_cls(
        loaded,
        engine=engine,
        venue=venue,
        filter_resolver=filter_resolver,
        execution_profile=execution_profile,
        initial_cash=init_cash,
        impact_bps=impact_bps,
    )
    rebalancer.restore(raw, execution_profile=execution_profile)
    _verify_checkpoint_ledger_binding(
        checkpoint_path=ckpt_path,
        raw=raw,
        rebalancer=rebalancer,
    )
    return rebalancer


def build_observed_account_snapshot(
    rebalancer: Any, *, checkpoint_ns: int
) -> ObservedAccountSnapshot:
    """Return observed account snapshot for EXEC-08 reconciliation."""
    if isinstance(rebalancer.venue, SimulatedTakerVenue):
        return rebalancer.venue.query_account_snapshot(checkpoint_ns=checkpoint_ns)
    open_orders = tuple(
        ObservedOrderSnapshot(
            client_order_id=o.client_order_id,
            symbol=o.symbol,
            side=o.side,
            order_state=o.state,
            original_qty=o.original_qty,
            cumulative_filled_qty=o.cumulative_filled_qty,
            remaining_qty=o.remaining_qty,
            order_px=o.order_px,
            reduce_only=o.reduce_only,
            intent_kind=o.intent_kind,
            exchange_event_ns=checkpoint_ns,
            order_type=o.order_type,
            stop_px=o.stop_px,
        )
        for o in sorted(rebalancer.engine.orders.values(), key=lambda x: x.client_order_id)
        if o.state not in TERMINAL_ORDER_STATES
    )
    return ObservedAccountSnapshot(
        checkpoint_ns=checkpoint_ns,
        connection_epoch=rebalancer.engine.connection_epoch + 1,
        cash=rebalancer.engine.cash,
        total_fees_usdt=rebalancer.engine.total_fees_usdt,
        positions={s: q for s, q in sorted(rebalancer.engine.positions.items()) if q != ZERO},
        open_orders=open_orders,
    )


def sync_engine_event_counter(engine: ExecutionSafetyEngine) -> None:
    """Restore monotonic event counter above persisted ledger event IDs after restart."""
    max_counter = max(
        engine._event_counter,
        len(engine.ledger.order_events)
        + len(engine.ledger.reconciliation_events)
        + len(engine.ledger.risk_state_events),
    )
    for eid in (
        [e.event_id for e in engine.ledger.order_events]
        + [e.reconcile_id for e in engine.ledger.reconciliation_events]
        + [e.event_id for e in engine.ledger.risk_state_events]
    ):
        tail = eid.rsplit("_", 1)[-1]
        if tail.isdigit():
            max_counter = max(max_counter, int(tail))
    engine._event_counter = max_counter


def serialize_ledger_to_jsonl(ledger: ExecutionEventLedger) -> str:
    """Serialize ExecutionEventLedger into JSONL compatible with ExecutionEventLedger.from_jsonl."""
    lines: list[str] = []
    for ev in ledger.intent_events:
        lines.append(canonical_json({"event_stream": "intent_events", "payload": ev}))

    streams = {
        "order_events": iter(ledger.order_events),
        "fill_events": iter(ledger.fill_events),
        "risk_state_events": iter(ledger.risk_state_events),
    }
    for stream_name in ledger.processing_streams:
        ev = next(streams[stream_name])
        lines.append(canonical_json({"event_stream": stream_name, "payload": ev}))

    for ev in ledger.markout_events:
        lines.append(canonical_json({"event_stream": "markout_events", "payload": ev}))
    for ev in ledger.funding_events:
        lines.append(canonical_json({"event_stream": "funding_events", "payload": ev}))
    for ev in ledger.reconciliation_events:
        lines.append(canonical_json({"event_stream": "reconciliation_events", "payload": ev}))
    return ("\n".join(lines) + "\n") if lines else ""


def load_ledger_from_jsonl_text(jsonl_text: str) -> ExecutionEventLedger:
    """Pure-stdlib helper restoring ExecutionEventLedger from in-memory JSONL lines."""
    ledger = ExecutionEventLedger()
    for raw_line in jsonl_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        rec = json.loads(line)
        stream = rec.get("event_stream") or rec.get("table")
        payload = rec["payload"]
        if stream == "intent_events":
            ledger.append_intent(IntentEvent(**payload))
        elif stream == "order_events":
            ledger.append_order(OrderEvent(**payload))
        elif stream == "fill_events":
            ledger.append_fill(FillEvent(**payload))
        elif stream == "markout_events":
            ledger.append_markout(MarkoutEvent(**payload))
        elif stream == "funding_events":
            ledger.append_funding(FundingEvent(**payload))
        elif stream == "reconciliation_events":
            ledger.append_reconciliation(ReconciliationEvent(**payload))
        elif stream == "risk_state_events":
            ledger.append_risk_state(RiskStateEvent(**payload))
    return ledger
