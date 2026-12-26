"""Read-only probes and sanitized operational projections."""

import json
from decimal import Decimal, InvalidOperation

from quant_core.manifest import ManifestStore
from quant_core.pilot1 import STEP
from quant_core.plugins.composite import CompositePortfolioPlugin
from quant_core.portfolio_rebalancer import REBALANCER_CHECKPOINT_KIND
from quant_core.shadow_v2 import (
    PORTFOLIO_SHADOW_CYCLES_TABLE,
    PORTFOLIO_SHADOW_TIERS_TABLE,
    SHADOW_OBSERVATIONS_TABLE,
)
from quant_core.strategy_b2_adapter import B2_STRATEGY_SPEC
from quant_transport.sqlite_util import open_readonly_sqlite, sqlite_table_exists

from ..agent.memory import StructuredMemory
from ..config import DOMAINS
from ..execution_store import ExecutionReader
from ..pilot1 import paper_opportunities, registered_manifests
from ..schemas import amount, envelope
from ..terminal_store import (
    APP_ID as TERMINAL_APP_ID,
)
from ..terminal_store import (
    BURNIN_NOTIFICATION_OUTBOX_TABLE,
    BURNIN_TELEMETRY_TABLE,
)
from . import READ_ERRORS, source
from .opportunities import _read_shadow_v2_opportunities


def probes(config):
    result = {}
    for name in DOMAINS:
        try:
            with source(config, name) as db:
                db.execute("SELECT name FROM sqlite_schema LIMIT 1").fetchone()
            result[name] = {
                "read_only": True,
                "status": "AVAILABLE",
                "size_bytes": config.domain(name).stat().st_size,
            }
        except READ_ERRORS:
            result[name] = {"read_only": True, "status": "UNAVAILABLE", "size_bytes": None}
    exec_probe = ExecutionReader(config.execution_db).probe()
    result["trade_execution"] = exec_probe
    return result


def heartbeat(config, store, now_ms, ttl_ms):
    try:
        with source(config, store) as db:
            row = db.execute(
                "SELECT tick,state,cycles FROM ticks WHERE tick<=? ORDER BY tick DESC LIMIT 1",
                (now_ms,),
            ).fetchone()
        if row:
            return envelope(
                [store],
                row["tick"],
                now_ms=now_ms,
                ttl_ms=ttl_ms,
                tick_state=row["state"],
                cycles=row["cycles"],
            )
    except READ_ERRORS:
        pass
    return envelope([store], tick_state=None, cycles=None)


def execution_worker_heartbeat(config, now_ms, ttl_ms=120_000):
    reader = ExecutionReader(config.execution_db)
    ws = reader.read_worker_state()
    if ws is None:
        return envelope(
            ["trade_execution"],
            tick_state=None,
            account_state=None,
            trade_mode=config.trade_mode,
        )
    if reader.pilot_checkpoint() is not None:
        ttl_ms = max(ttl_ms, 2 * STEP)
    return envelope(
        ["trade_execution"],
        ws["heartbeat_ms"],
        now_ms=now_ms,
        ttl_ms=ttl_ms,
        tick_state=ws["account_state"],
        account_state=ws["account_state"],
        trade_mode=ws["trade_mode"],
        kill_switch_armed=ws["kill_switch_armed"],
        daily_loss_tier=ws["daily_loss_tier"],
    )


def transport_rate(config, now_ms):
    try:
        with source(config, "market_evidence") as db:
            total, failed = db.execute(
                """SELECT count(*),sum(CASE WHEN issue='TLS_OR_WIRE_FAILURE' THEN 1 ELSE 0 END)
                FROM runs WHERE started_ms>? AND started_ms<=? AND state IN ('COMPLETE','FAILED')""",
                (now_ms - 3_600_000, now_ms),
            ).fetchone()
        return {
            "window_ms": 3_600_000,
            "denominator": "TERMINAL_RUNS",
            "runs": total,
            "failures": failed or 0,
            "rate": amount(Decimal(failed or 0) / total) if total else None,
        }
    except READ_ERRORS:
        return {
            "window_ms": 3_600_000,
            "denominator": "TERMINAL_RUNS",
            "runs": None,
            "failures": None,
            "rate": None,
        }


def active_strategy_manifests(config, now_ms) -> list[dict]:
    manifests: list[dict] = [
        {
            "strategy_id": B2_STRATEGY_SPEC.strategy_id,
            "strategy_version": B2_STRATEGY_SPEC.version,
            "spec_sha256": B2_STRATEGY_SPEC.spec_sha256,
            "observation_mode": "ELIGIBLE",
        }
    ]
    registered = registered_manifests(config, now_ms)

    def identity(row):
        return row["strategy_id"], row["spec_sha256"], row["observation_mode"]

    index = {identity(row): row for row in registered}
    try:
        with source(config, "prospective_scorecard") as db:
            if sqlite_table_exists(db, SHADOW_OBSERVATIONS_TABLE):
                rows = db.execute(
                    f"""SELECT DISTINCT strategy_id, strategy_version, spec_sha256,
                        artifact_sha256, observation_mode FROM {SHADOW_OBSERVATIONS_TABLE}
                        WHERE cycle_ms<=? ORDER BY strategy_id, strategy_version, spec_sha256""",
                    (now_ms,),
                )
                for row in rows:
                    index.setdefault(identity(row), dict(row))
        latest = _read_shadow_v2_opportunities(config, now_ms)
    except READ_ERRORS:
        latest = []
    try:
        latest.extend(paper_opportunities(config, now_ms))
    except READ_ERRORS:
        pass
    seen = set()
    for item in sorted(latest, key=lambda r: (-r["as_of_ms"], r["symbol"])):
        key = identity(item)
        if key in index and key not in seen:
            seen.add(key)
            index[key].update(
                {
                    field: item[field]
                    for field in (
                        "filter_meta",
                        "batch_sync_count",
                        "symbol",
                        "as_of_ms",
                        "exit_policy",
                    )
                }
            )
    manifests.extend(index.values())
    return manifests


def _sum_abs_weights(weights: dict | None) -> str:
    if not isinstance(weights, dict):
        return "0"
    total = Decimal("0")
    for raw in weights.values():
        if raw is None:
            continue
        total += abs(Decimal(str(raw)))
    return amount(total) or "0"


def _derive_catastrophe_stop_status(
    *,
    worker_state: dict | None,
    active_stops: dict | None,
    has_catastrophe_spec: bool,
    trade_mode: str | None = None,
) -> tuple[str, int]:
    """Classify protective stop coverage without conflating config/sim with confirmed live stops.

    States:
      - ``CONFIGURED_FLAT``: catastrophe stop configured, no open positions.
      - ``SIMULATED_PROTECTED``: open positions covered in simulation/shadow mode (not live-confirmed).
      - ``PENDING_PROTECTION``: open positions with uncovered qty and in-flight protective stop order.
      - ``CONFIRMED_PROTECTED``: open positions fully covered by confirmed live exchange stop orders.
      - ``UNPROTECTED_FAULT``: open positions with uncovered qty and no pending protective stop order.
      - ``UNKNOWN``: flat and no catastrophe stop specification configured.
    """
    active_map = active_stops if isinstance(active_stops, dict) else {}
    positions = (worker_state or {}).get("positions") or []
    open_orders = (worker_state or {}).get("open_orders") or []
    effective_mode = str(trade_mode or (worker_state or {}).get("trade_mode") or "").upper()
    is_simulated = effective_mode in ("", "DISABLED", "SIMULATION", "SIMULATED", "SHADOW", "SHADOW_OBSERVATION")

    pending_stop_symbols = {
        str(o.get("symbol"))
        for o in open_orders
        if str(o.get("intent_kind") or "") == "PROTECTIVE_STOP"
        and str(o.get("state") or "")
        in ("CREATED", "VALIDATED", "RESERVED", "SUBMIT_UNKNOWN", "CANCEL_PENDING")
    }

    if not positions:
        return ("CONFIGURED_FLAT" if has_catastrophe_spec else "UNKNOWN"), len(active_map)

    covered_all = True
    covered_any = False
    pending_any = False
    for pos in positions:
        sym = pos.get("symbol")
        req_qty = Decimal(str(pos.get("required_protection_qty") or pos.get("position_qty") or "0"))
        raw_cov = pos.get("protection_covered_qty")
        if raw_cov is not None:
            cov_qty = Decimal(str(raw_cov))
        elif sym in active_map:
            cov_qty = Decimal(str((active_map.get(sym) or {}).get("qty") or "0"))
        else:
            cov_qty = Decimal("0")
        pos_status = str(pos.get("protection_status") or "").upper()
        if cov_qty > 0:
            covered_any = True
        uncovered = req_qty > 0 and cov_qty < req_qty
        explicit_unconfirmed = pos_status in (
            "UNPROTECTED",
            "PARTIAL_PROTECTED",
            "PARTIAL_PROTECTION",
            "PENDING_PROTECTION",
            "UNKNOWN",
            "UNPROTECTED_FAULT",
        )
        if uncovered or explicit_unconfirmed:
            covered_all = False
            if sym in pending_stop_symbols or pos_status == "PENDING_PROTECTION":
                pending_any = True

    if covered_all and covered_any:
        state = "SIMULATED_PROTECTED" if is_simulated else "CONFIRMED_PROTECTED"
        return state, max(len(active_map), len(positions))
    if pending_any:
        return "PENDING_PROTECTION", len(active_map)
    return "UNPROTECTED_FAULT", len(active_map)


def active_portfolio_manifest(config, now_ms) -> dict | None:
    """Return sanitized active ABI-V4 portfolio_manifest summary for terminal/ops alignment."""
    reader = ExecutionReader(config.execution_db)
    saved = None
    worker_state = None
    try:
        saved = reader.pilot_checkpoint()
        worker_state = reader.read_worker_state()
    except READ_ERRORS:
        saved = None
        worker_state = None

    # Priority 1: Live/Simulation V4 PortfolioRebalancer checkpoint in trade_execution.sqlite.
    if isinstance(saved, dict) and saved.get("kind") == REBALANCER_CHECKPOINT_KIND:
        manifest_meta = saved.get("manifest") or {}
        exec_prof = manifest_meta.get("execution_profile") or {}
        cat_stop = manifest_meta.get("catastrophe_stop") or {}
        symbols = list(manifest_meta.get("symbols") or ())
        latest = saved.get("latest_decision") if isinstance(saved.get("latest_decision"), dict) else {}
        raw_targets = latest.get("target_weights") if isinstance(latest.get("target_weights"), dict) else {}
        target_weights = {
            sym: amount(raw_targets.get(sym, "0")) or "0"
            for sym in (sorted(raw_targets) if raw_targets else symbols)
        }
        raw_realized = latest.get("realized_weights") if isinstance(latest.get("realized_weights"), dict) else None
        realized_weights = (
            {sym: amount(raw_realized.get(sym, "0")) or "0" for sym in sorted(raw_realized)}
            if raw_realized is not None
            else None
        )
        target_gross = _sum_abs_weights(target_weights)
        gross_leverage = (
            _sum_abs_weights(realized_weights) if realized_weights is not None else target_gross
        )
        max_gross = amount(exec_prof.get("max_gross_leverage") or "1.85") or "1.85"
        max_leg = amount(exec_prof.get("max_leg_leverage") or "0.95") or "0.95"
        active_stops = saved.get("active_stops") if isinstance(saved.get("active_stops"), dict) else {}
        effective_trade_mode = (worker_state or {}).get("trade_mode") or getattr(config, "trade_mode", "DISABLED")
        stop_status, stop_count = _derive_catastrophe_stop_status(
            worker_state=worker_state,
            active_stops=active_stops,
            has_catastrophe_spec=bool(cat_stop),
            trade_mode=effective_trade_mode,
        )
        stop_prices = {
            sym: amount(info.get("stop_px"))
            for sym, info in sorted(active_stops.items())
            if isinstance(info, dict) and info.get("stop_px") is not None
        }
        if not stop_prices and isinstance(latest.get("catastrophe_stops"), dict):
            stop_prices = {
                sym: amount(px)
                for sym, px in sorted(latest["catastrophe_stops"].items())
                if px is not None
            }
        as_of = latest.get("as_of_ms", latest.get("decision_ms"))
        if type(as_of) is not int:
            as_of = (worker_state or {}).get("updated_ms")
        return {
            "abi_version": manifest_meta.get("abi_version", "V4.0"),
            "strategy_id": saved["strategy_id"],
            "strategy_version": saved["strategy_version"],
            "spec_sha256": saved["spec_sha256"],
            "artifact_sha256": saved["artifact_sha256"],
            "observation_mode": "SIMULATION"
            if str(effective_trade_mode).upper() in ("DISABLED", "SIMULATION", "SIMULATED", "SHADOW", "SHADOW_OBSERVATION")
            else str(effective_trade_mode).upper(),
            "trade_mode": effective_trade_mode,
            "symbols": symbols,
            "target_weights": target_weights,
            "symbol_weights": dict(target_weights),
            "sleeve_weights": None,
            "realized_weights": realized_weights,
            "gross_leverage": gross_leverage,
            "target_gross_leverage": target_gross,
            "max_gross_leverage": max_gross,
            "max_leg_leverage": max_leg,
            "catastrophe_stop_status": stop_status,
            "algo_sl_status": stop_status,
            "active_stop_count": stop_count,
            "catastrophe_stops": stop_prices,
            "as_of_ms": as_of,
        }

    # Priority 2: Declarative V4 manifest configured in active_manifests.json (shadow/pre-first-cycle).
    try:
        reg = registered_manifests(config, now_ms)
    except READ_ERRORS:
        reg = []
    v4_entries = [m for m in reg if m.get("abi_version") == "V4.0"]
    if not v4_entries:
        return None
    chosen = next((m for m in v4_entries if m.get("observation_mode") == "SIMULATION"), v4_entries[0])
    symbols = list(chosen.get("symbols") or ())
    exec_prof = chosen.get("execution_profile") or {}
    cat_stop = chosen.get("catastrophe_stop") or {}
    target_weights = {sym: "0" for sym in symbols}
    stop_prices: dict[str, str | None] = {}
    as_of_ms = None
    try:
        with source(config, "prospective_scorecard") as db:
            if sqlite_table_exists(db, PORTFOLIO_SHADOW_CYCLES_TABLE):
                row = db.execute(
                    f"""SELECT cycle_ms, target_weights_json, catastrophe_stops_json
                        FROM {PORTFOLIO_SHADOW_CYCLES_TABLE}
                        WHERE strategy_id=? AND spec_sha256=? AND cycle_ms<=?
                        ORDER BY cycle_ms DESC LIMIT 1""",
                    (chosen["strategy_id"], chosen["spec_sha256"], now_ms),
                ).fetchone()
                if row is not None:
                    as_of_ms = int(row["cycle_ms"])
                    parsed_w = json.loads(row["target_weights_json"])
                    if isinstance(parsed_w, dict):
                        target_weights = {
                            sym: amount(parsed_w.get(sym, "0")) or "0"
                            for sym in sorted(parsed_w)
                        }
                    parsed_s = json.loads(row["catastrophe_stops_json"])
                    if isinstance(parsed_s, dict):
                        stop_prices = {
                            sym: amount(px) for sym, px in sorted(parsed_s.items()) if px is not None
                        }
    except READ_ERRORS:
        pass
    target_gross = _sum_abs_weights(target_weights)

    def _dec_val(raw: str | None) -> Decimal | None:
        if raw is None:
            return None
        try:
            d = Decimal(raw)
        except (InvalidOperation, TypeError, ValueError):
            return None
        return d if d.is_finite() else None

    nonzero_targets = sorted(
        sym
        for sym, w_str in target_weights.items()
        if (w_d := _dec_val(w_str)) is not None and w_d != Decimal("0")
    )
    valid_proposed_stops = {
        sym
        for sym, px_str in stop_prices.items()
        if (px_d := _dec_val(px_str)) is not None and px_d > Decimal("0")
    }
    covered_targets = [sym for sym in nonzero_targets if sym in valid_proposed_stops]
    uncovered_targets = [sym for sym in nonzero_targets if sym not in valid_proposed_stops]

    if not cat_stop:
        stop_status = "UNKNOWN"
    elif not nonzero_targets:
        stop_status = "CONFIGURED_FLAT"
    elif not uncovered_targets:
        stop_status = "SIMULATED_PROTECTED"
    elif covered_targets:
        stop_status = "PARTIAL_PROTECTION"
    else:
        stop_status = "UNPROTECTED_FAULT"
    return {
        "abi_version": chosen.get("abi_version", "V4.0"),
        "strategy_id": chosen["strategy_id"],
        "strategy_version": chosen["strategy_version"],
        "spec_sha256": chosen["spec_sha256"],
        "artifact_sha256": chosen["artifact_sha256"],
        "observation_mode": chosen.get("observation_mode", "SHADOW_OBSERVATION"),
        "symbols": symbols,
        "target_weights": target_weights,
        "symbol_weights": dict(target_weights),
        "sleeve_weights": None,
        "realized_weights": None,
        "gross_leverage": target_gross,
        "target_gross_leverage": target_gross,
        "max_gross_leverage": amount(exec_prof.get("max_gross_leverage") or "1.85") or "1.85",
        "max_leg_leverage": amount(exec_prof.get("max_leg_leverage") or "0.95") or "0.95",
        "catastrophe_stop_status": stop_status,
        "algo_sl_status": stop_status,
        "active_stop_count": 0,
        "proposed_stop_count": len(valid_proposed_stops),
        "nonzero_target_count": len(nonzero_targets),
        "covered_target_count": len(covered_targets),
        "uncovered_target_symbols": uncovered_targets,
        "catastrophe_stops": stop_prices,
        "as_of_ms": as_of_ms,
    }


def pilot_burnin_status(config, *, store=None) -> dict | None:
    """Read persisted PILOT-1 burn-in telemetry strictly read-only from terminal_app.sqlite."""
    row = None
    pending_notifications = 0
    try:
        if store is not None:
            row = store.read_burnin_telemetry()
            pending_notifications = store.count_pending_notification_outbox()
        elif config.terminal_db.exists():
            with open_readonly_sqlite(
                config.terminal_db,
                app_id=TERMINAL_APP_ID,
                user_version=1,
                require_delete_journal=True,
            ) as db:
                if sqlite_table_exists(db, BURNIN_TELEMETRY_TABLE):
                    raw = db.execute(
                        f"""SELECT runner_id, updated_ms, last_slot_ms, latest_venue_slot_ms,
                                   cursor_lag_slots, venue_clock_offset_ms, venue_bracket_width_ms,
                                   consecutive_errors, degraded_reason, last_slot_mode,
                                   live_slot_count, backfill_slot_count,
                                   last_live_slot_ms, last_backfill_slot_ms,
                                   last_live_completed_ms, last_live_latency_ms,
                                   catchup_mode, max_catchup_slots
                            FROM {BURNIN_TELEMETRY_TABLE}
                            WHERE runner_id='pilot1_stage_a'"""
                    ).fetchone()
                    if raw is not None:
                        row = {
                            "runner_id": raw[0],
                            "updated_ms": int(raw[1]),
                            "last_slot_ms": raw[2],
                            "latest_venue_slot_ms": raw[3],
                            "cursor_lag_slots": raw[4],
                            "venue_clock_offset_ms": raw[5],
                            "venue_bracket_width_ms": raw[6],
                            "consecutive_errors": int(raw[7]),
                            "degraded_reason": raw[8],
                            "last_slot_mode": raw[9],
                            "live_slot_count": int(raw[10]),
                            "backfill_slot_count": int(raw[11]),
                            "last_live_slot_ms": raw[12],
                            "last_backfill_slot_ms": raw[13],
                            "last_live_completed_ms": raw[14],
                            "last_live_latency_ms": raw[15],
                            "catchup_mode": raw[16],
                            "max_catchup_slots": raw[17],
                        }
                if sqlite_table_exists(db, BURNIN_NOTIFICATION_OUTBOX_TABLE):
                    cnt = db.execute(
                        f"SELECT count(*) FROM {BURNIN_NOTIFICATION_OUTBOX_TABLE} WHERE status='PENDING'"
                    ).fetchone()
                    pending_notifications = int(cnt[0]) if cnt is not None else 0
    except READ_ERRORS:
        return None
    if row is None:
        return None
    degraded = row["consecutive_errors"] > 0 or row["degraded_reason"] is not None
    return {
        "status": "DEGRADED" if degraded else "HEALTHY",
        "updated_ms": row["updated_ms"],
        "last_slot_ms": row["last_slot_ms"],
        "latest_venue_slot_ms": row["latest_venue_slot_ms"],
        "cursor_lag_slots": row["cursor_lag_slots"],
        "venue_clock_offset_ms": row["venue_clock_offset_ms"],
        "venue_bracket_width_ms": row["venue_bracket_width_ms"],
        "consecutive_errors": row["consecutive_errors"],
        "degraded_reason": row["degraded_reason"],
        "last_slot_mode": row["last_slot_mode"],
        "live_slot_count": row["live_slot_count"],
        "backfill_slot_count": row["backfill_slot_count"],
        "last_live_slot_ms": row["last_live_slot_ms"],
        "last_backfill_slot_ms": row["last_backfill_slot_ms"],
        "last_live_completed_ms": row["last_live_completed_ms"],
        "last_live_latency_ms": row["last_live_latency_ms"],
        "catchup_mode": row["catchup_mode"],
        "max_catchup_slots": row["max_catchup_slots"],
        "pending_notifications": pending_notifications,
    }


def _latest_shadow_return_pct(config, strategy_id: str, spec_sha256: str | None, now_ms: int) -> str | None:
    try:
        with source(config, "prospective_scorecard") as db:
            if not sqlite_table_exists(db, PORTFOLIO_SHADOW_TIERS_TABLE):
                return None
            if spec_sha256:
                first_row = db.execute(
                    f"""SELECT tier_usdt, equity_before_usdt FROM {PORTFOLIO_SHADOW_TIERS_TABLE}
                        WHERE strategy_id=? AND spec_sha256=? AND cycle_ms<=?
                        ORDER BY cycle_ms ASC, CAST(tier_usdt AS REAL) DESC LIMIT 1""",
                    (strategy_id, spec_sha256, now_ms),
                ).fetchone()
                last_row = (
                    db.execute(
                        f"""SELECT equity_after_usdt FROM {PORTFOLIO_SHADOW_TIERS_TABLE}
                            WHERE strategy_id=? AND spec_sha256=? AND tier_usdt=? AND cycle_ms<=?
                            ORDER BY cycle_ms DESC LIMIT 1""",
                        (strategy_id, spec_sha256, first_row["tier_usdt"], now_ms),
                    ).fetchone()
                    if first_row is not None
                    else None
                )
            else:
                return None
            if first_row is None or last_row is None:
                return None
            start_eq = Decimal(str(first_row["equity_before_usdt"]))
            end_eq = Decimal(str(last_row["equity_after_usdt"]))
            if start_eq <= Decimal("0"):
                return None
            return amount(((end_eq - start_eq) / start_eq * Decimal("100")).quantize(Decimal("0.01")))
    except (*READ_ERRORS, InvalidOperation, ValueError, TypeError):
        return None


def strategy_control_projection(config, now_ms: int) -> dict:
    """Read-only P1 strategy catalog, writability flags, and reload_required projection."""
    store = ManifestStore(config.state_root)
    try:
        exists = store.exists()
    except Exception:  # noqa: BLE001 - fail closed read-only on corrupt/unsafe store
        return {
            "strategy_writable": False,
            "shadow_writable": False,
            "reload_required": False,
        }
    if not exists:
        return {
            "strategy_writable": False,
            "shadow_writable": False,
            "reload_required": False,
        }
    try:
        doc = store.load()
    except Exception:  # noqa: BLE001
        return {
            "strategy_writable": False,
            "shadow_writable": False,
            "reload_required": False,
        }

    worker_state = None
    saved = None
    try:
        reader = ExecutionReader(config.execution_db)
        worker_state = reader.read_worker_state()
        saved = reader.pilot_checkpoint()
    except READ_ERRORS:
        worker_state = None
        saved = None

    loaded_active_ver = (
        worker_state.get("loaded_active_config_version")
        if isinstance(worker_state, dict)
        else None
    )
    child_modes: dict[str, str] = {}
    if isinstance(worker_state, dict) and isinstance(worker_state.get("child_modes"), dict):
        child_modes = {str(k): str(v) for k, v in worker_state["child_modes"].items()}
    single_mode = (
        worker_state.get("single_strategy_mode")
        if isinstance(worker_state, dict) and isinstance(worker_state.get("single_strategy_mode"), str)
        else None
    )

    live_ret_by_id: dict[str, str] = {}
    if (
        isinstance(saved, dict)
        and saved.get("kind") == REBALANCER_CHECKPOINT_KIND
        and isinstance(worker_state, dict)
    ):
        try:
            init_cash = Decimal(str(saved.get("initial_cash_usdt") or "0"))
            cur_nav = Decimal(str(worker_state.get("current_nav_usdt") or "0"))
            if init_cash > Decimal("0"):
                ret_str = amount(((cur_nav - init_cash) / init_cash * Decimal("100")).quantize(Decimal("0.01")))
                if ret_str is not None:
                    if saved.get("strategy_id") == "COMPOSITE_PORTFOLIO_V1":
                        for cid in child_modes:
                            live_ret_by_id[cid] = ret_str
                    else:
                        live_ret_by_id[str(saved.get("strategy_id"))] = ret_str
        except (InvalidOperation, ValueError, TypeError):
            pass

    catalog_rows: list[dict] = []
    active_allocations: dict[str, str] = {}
    strategy_states: dict[str, str] = {}
    for entry in doc.catalog:
        eff_mode = entry.mode
        if entry.strategy_id in child_modes and entry.mode in ("ACTIVE", "PAUSE_NEW_ENTRIES", "FLATTEN_AND_PAUSE"):
            eff_mode = child_modes[entry.strategy_id]
        elif (
            single_mode is not None
            and isinstance(saved, dict)
            and saved.get("strategy_id") == entry.strategy_id
            and entry.mode in ("ACTIVE", "PAUSE_NEW_ENTRIES", "FLATTEN_AND_PAUSE")
        ):
            eff_mode = single_mode
        alloc_str = amount(entry.allocation) or "0"
        if entry.allocation > Decimal("0"):
            active_allocations[entry.strategy_id] = alloc_str
        strategy_states[entry.strategy_id] = eff_mode

        dm = dict(entry.dev_metrics) if entry.dev_metrics is not None else {}
        dev_net = dm.get("net") or dm.get("net_return_pct")
        dev_sharpe = dm.get("sharpe")
        dev_dd = dm.get("drawdown") or dm.get("peak_dd_pct")
        sh_ret = _latest_shadow_return_pct(config, entry.strategy_id, entry.spec_sha256, now_ms)
        live_ret = live_ret_by_id.get(entry.strategy_id)

        catalog_rows.append(
            {
                "strategy_id": entry.strategy_id,
                "strategy_version": entry.strategy_version,
                "qualification": entry.qualification,
                "mode": eff_mode,
                "allocation": alloc_str,
                "governance_ceiling": entry.governance_ceiling,
                "spec_sha256": entry.spec_sha256,
                "artifact_sha256": entry.artifact_sha256,
                "dev": {
                    "net": dev_net if dev_net is not None else "—",
                    "sharpe": dev_sharpe if dev_sharpe is not None else "—",
                    "drawdown": dev_dd if dev_dd is not None else "—",
                },
                "dev_benchmark": {
                    "net_return_pct": dev_net,
                    "sharpe": dev_sharpe,
                    "peak_dd_pct": dev_dd,
                },
                "shadow": sh_ret,
                "live": live_ret,
                "forward_attribution": {
                    "shadow": {"net_return_pct": sh_ret} if sh_ret is not None else None,
                    "live": {"net_return_pct": live_ret} if live_ret is not None else None,
                },
            }
        )

    reload_required = bool(
        doc.reload_required
        or (
            isinstance(loaded_active_ver, int)
            and loaded_active_ver != doc.active_config_version
        )
    )
    return {
        "strategy_catalog": catalog_rows,
        "active_allocations": active_allocations,
        "strategy_states": strategy_states,
        "config_version": doc.config_version,
        "active_config_version": doc.active_config_version,
        "reload_required": reload_required,
        "shadow_writable": config.trade_mode in ("DISABLED", "SIMULATION", "LIVE_PILOT"),
        "strategy_writable": config.trade_mode == "SIMULATION",
    }


def ops(config, now_ms, *, store=None):
    radar = heartbeat(config, "radar_ops", now_ms, config.market_ttl_ms)
    guardian = heartbeat(config, "guardian_ticks", now_ms, 120_000)
    exec_worker = execution_worker_heartbeat(config, now_ms, 120_000)
    try:
        with source(config, "radar_ops") as db:
            count = db.execute(
                "SELECT sum(llm_calls_used) FROM runtime_cycles WHERE cycle_utc>=strftime('%Y-%m-%dT%H:%M:%fZ',?/1000.0,'unixepoch','-1 hour') AND cycle_utc<=strftime('%Y-%m-%dT%H:%M:%fZ',?/1000.0,'unixepoch')",
                (now_ms, now_ms),
            ).fetchone()[0]
    except READ_ERRORS:
        count = None

    ai_info = {"calls_last_hour": count, "tokens": None, "token_usage_source": "unknown", "cost": None}
    if store is not None:
        try:
            usage = StructuredMemory(store).ai_usage_last_hour(now_ms)
            ai_info["runs_last_hour"] = usage["runs_last_hour"]
            ai_info["fallback_runs_last_hour"] = usage["fallback_runs_last_hour"]
            ai_info["tokens"] = usage["tokens"]
            ai_info["token_usage_source"] = usage["token_usage_source"]
            ai_info["cost"] = usage["cost"]
            if ai_info["calls_last_hour"] is None and usage["runs_last_hour"]:
                ai_info["calls_last_hour"] = usage["runs_last_hour"]
        except READ_ERRORS:
            pass

    portfolio_manifest = active_portfolio_manifest(config, now_ms)
    reg_manifests = registered_manifests(config, now_ms)
    control = strategy_control_projection(config, now_ms)
    # Keep import used only for runtime typing clarity.
    _ = CompositePortfolioPlugin

    stamps = [h["as_of_ms"] for h in (radar, guardian) if h["as_of_ms"] is not None]
    if stamps:
        state = (
            "AVAILABLE"
            if all(h["freshness_status"] == "AVAILABLE" for h in (radar, guardian))
            else "STALE"
        )
        ops_as_of = min(stamps)
    elif exec_worker["as_of_ms"] is not None:
        state = exec_worker["freshness_status"]
        ops_as_of = exec_worker["as_of_ms"]
    elif portfolio_manifest is not None:
        state = "AVAILABLE"
        ops_as_of = portfolio_manifest.get("as_of_ms") or now_ms
    elif control.get("strategy_catalog") is not None:
        state = "AVAILABLE"
        ops_as_of = now_ms
    else:
        state = "UNAVAILABLE"
        ops_as_of = None
    return envelope(
        ["radar_ops", "guardian_ticks", "market_evidence", "trade_execution"],
        ops_as_of,
        status=state,
        radar=radar,
        guardian=guardian,
        execution_worker=exec_worker,
        transport=transport_rate(config, now_ms),
        databases=probes(config),
        strategy_manifests=active_strategy_manifests(config, now_ms),
        registered_manifests=reg_manifests,
        portfolio_manifest=portfolio_manifest,
        ai=ai_info,
        pilot_burnin=pilot_burnin_status(config, store=store),
        **control,
    )


def incidents(config, now_ms):
    try:
        with source(config, "workspace_state") as db:
            rows = db.execute(
                """SELECT incident_id,alert_type,state,current_severity,first_seen_ms,last_seen_ms,
                occurrence_count,evidence_freshness,
                EXISTS(SELECT 1 FROM guardian_incident_notifications n
                       WHERE n.incident_id=i.incident_id AND n.state='PROVIDER_ACK') provider_ack
                FROM guardian_incidents i WHERE last_seen_ms<=? ORDER BY last_seen_ms DESC LIMIT 100""",
                (now_ms,),
            ).fetchall()
        items = [
            dict(row)
            | {"provider_ack": bool(row["provider_ack"]), "acknowledgment_status": "UNKNOWN"}
            for row in rows
        ]
        stamp = max((i["last_seen_ms"] for i in items), default=None)
        return envelope(
            ["workspace_state"], stamp, now_ms=now_ms, ttl_ms=config.market_ttl_ms, incidents=items
        )
    except READ_ERRORS:
        return envelope(["workspace_state"], incidents=[])
