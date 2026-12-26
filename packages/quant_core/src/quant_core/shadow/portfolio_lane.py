"""Pure-stdlib parallel multi-tier ABI-V4 Portfolio Shadow lane ($500/$1k/$2k/$5k) & SQLite writer."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any

from quant_transport.budget import secure_database
from quant_transport.sqlite_util import open_readonly_sqlite, open_rw_sqlite

from ..execution_kernel import (
    NS_PER_MS,
    ZERO,
    EffectiveFilterSpec,
    ExecutionSafetyEngine,
    ExecutionSinkKind,
    resolve_effective_filter,
)
from ..manifest_loader import LoadedPortfolioPlugin
from ..portfolio_v2 import (
    HOLD_STRATEGY_IDS,
    PORTFOLIO_STATE_SYMBOL,
    CandidateManifestV2,
    PortfolioPluginV2,
    PortfolioTargetDecisionV2,
)
from ..prospective_scorecard import _APP_ID as SCORECARD_APP_ID
from ..prospective_scorecard import _DDL as SCORECARD_BASE_DDL
from ..rebalancer import (
    DEFAULT_REBALANCE_IMPACT_BPS,
    PortfolioRebalancer,
    _estimate_atr_24h_from_frame,
    _extract_marks_from_frame,
    build_portfolio_safety_config,
    load_ledger_from_jsonl_text,
    serialize_ledger_to_jsonl,
    sync_engine_event_counter,
)
from ..strategy_contracts import (
    DAY_MS,
    canonical_encode,
    canonical_sha256,
    require_contract,
    require_exact_int,
)
from ..strategy_v2 import (
    CrossAssetFrameV2,
    StrategyStateV2,
    format_canonical_decimal,
    parse_strict_decimal,
)
from .attribution import (
    DEFAULT_SHADOW_CAPITAL_TIERS_USDT,
    PORTFOLIO_SHADOW_CYCLES_TABLE,
    PORTFOLIO_SHADOW_STATE_TABLE,
    PORTFOLIO_SHADOW_SUPPRESSED_TABLE,
    PORTFOLIO_SHADOW_TIERS_TABLE,
    PORTFOLIO_SHADOW_V4_DDL,
    PortfolioShadowCycleRecord,
    PortfolioTierSnapshotRecord,
    compute_portfolio_cycle_payload_sha256,
    compute_tier_snapshot_payload_sha256,
    portfolio_cycle_from_row,
    tier_snapshot_from_row,
)
from .legacy_v2 import (
    SHADOW_OBSERVATION_MODE,
    SHADOW_V2_DDL,
    ShadowIsolationError,
)


class PortfolioShadowLaneV2:
    """Parallel multi-tier ABI-V4 Shadow runner ($500 / $1,000 / $2,000 / $5,000) in scorecard SQLite.

    All capital tiers evaluate the IDENTICAL CrossAssetFrameV2 and PortfolioTargetDecisionV2
    from each registered PortfolioPluginV2, executing independently on isolated SHADOW_SIM
    PortfolioRebalancer engines so lot-floor & min_notional gaps are measured truthfully.
    """

    def __init__(
        self,
        scorecard_db: Path,
        *,
        capital_tiers_usdt: Sequence[Decimal | str | int] = DEFAULT_SHADOW_CAPITAL_TIERS_USDT,
        filter_resolver: Callable[[str, int], EffectiveFilterSpec | None] | None = None,
        impact_bps: Decimal = DEFAULT_REBALANCE_IMPACT_BPS,
    ) -> None:
        self.path = Path(scorecard_db).absolute()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        secure_database(self.path)
        parsed_tiers: list[Decimal] = []
        for raw in capital_tiers_usdt:
            d = parse_strict_decimal(raw, "capital_tiers_usdt", positive=True)
            assert d is not None
            parsed_tiers.append(d)
        require_contract(len(parsed_tiers) > 0, "EMPTY_SHADOW_CAPITAL_TIERS")
        self.capital_tiers_usdt: tuple[Decimal, ...] = tuple(sorted(set(parsed_tiers)))
        self.filter_resolver = filter_resolver or resolve_effective_filter
        self.impact_bps = parse_strict_decimal(impact_bps, "impact_bps", nonnegative=True)
        assert self.impact_bps is not None
        self._plugins: dict[str, tuple[CandidateManifestV2, PortfolioPluginV2]] = {}
        self._tier_rebalancers: dict[tuple[str, str], PortfolioRebalancer] = {}
        self._cum_slippage: dict[tuple[str, str], Decimal] = {}
        with self._write():
            pass

    @contextmanager
    def _write(self):
        with open_rw_sqlite(
            self.path,
            mode="rw",
            timeout=3,
            synchronous="FULL",
            foreign_keys=True,
            require_delete_journal=True,
            begin="IMMEDIATE",
            error_cls=ValueError,
            error_code="SHADOW_SCORECARD_JOURNAL",
        ) as db:
            identity = db.execute("PRAGMA application_id").fetchone()[0]
            if identity == 0 and db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone() is None:
                for stmt in SCORECARD_BASE_DDL:
                    db.execute(stmt)
                db.execute(f"PRAGMA application_id={SCORECARD_APP_ID}")
            else:
                require_contract(identity == SCORECARD_APP_ID, "SCORECARD_IDENTITY_MISMATCH")
            for stmt in SHADOW_V2_DDL:
                db.execute(stmt)
            for stmt in PORTFOLIO_SHADOW_V4_DDL:
                db.execute(stmt)
            yield db

    @contextmanager
    def _read(self):
        with open_readonly_sqlite(
            self.path,
            app_id=SCORECARD_APP_ID,
            user_version=0,
            require_delete_journal=True,
            row_factory=sqlite3.Row,
        ) as db:
            yield db

    @staticmethod
    def _plugin_key(manifest: CandidateManifestV2) -> str:
        return f"{manifest.strategy_id}@{manifest.strategy_version}:{manifest.spec_sha256}"

    def register(self, loaded: LoadedPortfolioPlugin | PortfolioPluginV2) -> CandidateManifestV2:
        if isinstance(loaded, LoadedPortfolioPlugin):
            manifest = loaded.manifest
            plugin = loaded.plugin
        else:
            require_contract(isinstance(loaded, PortfolioPluginV2), "INVALID_PORTFOLIO_PLUGIN_V2")
            manifest = loaded.manifest_v2
            plugin = loaded
        require_contract(
            manifest.strategy_id not in HOLD_STRATEGY_IDS
            and plugin.manifest_v2.strategy_id not in HOLD_STRATEGY_IDS,
            "STRATEGY_ON_HOLD",
            manifest.strategy_id,
        )
        key = self._plugin_key(manifest)
        require_contract(key not in self._plugins, "DUPLICATE_PORTFOLIO_SHADOW_PLUGIN", key)
        self._plugins[key] = (manifest, plugin)
        return manifest

    @property
    def registered_manifests(self) -> tuple[CandidateManifestV2, ...]:
        return tuple(m for m, _ in self._plugins.values())

    def submit_to_layer3(self, *args: Any, **kwargs: Any) -> None:
        """Hard isolation boundary: L4 Portfolio Shadow lane is permanently blocked from Layer 3."""
        del args, kwargs
        raise ShadowIsolationError(
            "L4_SHADOW_CANNOT_SUBMIT_TO_LAYER3",
            "PortfolioShadowLaneV2 is strictly SHADOW_OBSERVATION and cannot submit to Layer 3",
        )

    def _load_signal_state(
        self, db: sqlite3.Connection, manifest: CandidateManifestV2
    ) -> StrategyStateV2 | None:
        row = db.execute(
            f"""SELECT state_json, state_sha256 FROM {PORTFOLIO_SHADOW_STATE_TABLE}
                WHERE strategy_id=? AND strategy_version=? AND spec_sha256=? AND tier_key='SIGNAL'""",
            (manifest.strategy_id, manifest.strategy_version, manifest.spec_sha256),
        ).fetchone()
        if row is None:
            return None
        state = StrategyStateV2.from_json(row["state_json"], expected_sha256=row["state_sha256"])
        require_contract(state.symbol == PORTFOLIO_STATE_SYMBOL, "PORTFOLIO_STATE_SYMBOL_MISMATCH")
        return state

    def _get_or_restore_tier_rebalancer(
        self,
        db: sqlite3.Connection,
        *,
        manifest: CandidateManifestV2,
        plugin: PortfolioPluginV2,
        tier_usdt: Decimal,
        cycle_ms: int,
    ) -> PortfolioRebalancer:
        tier_label = format_canonical_decimal(tier_usdt) or str(tier_usdt)
        cache_key = (self._plugin_key(manifest), tier_label)
        cached = self._tier_rebalancers.get(cache_key)
        if cached is not None:
            return cached

        row = db.execute(
            f"""SELECT rebalancer_checkpoint_json, ledger_jsonl FROM {PORTFOLIO_SHADOW_STATE_TABLE}
                WHERE strategy_id=? AND strategy_version=? AND spec_sha256=? AND tier_key=?""",
            (manifest.strategy_id, manifest.strategy_version, manifest.spec_sha256, tier_label),
        ).fetchone()

        cfg = build_portfolio_safety_config(
            manifest,
            run_id=f"shv4-{manifest.strategy_id}-t{tier_label}-{manifest.spec_sha256[:8]}",
            sink=ExecutionSinkKind.SHADOW_SIM,
            initial_cash=tier_usdt,
        )
        if row is not None and row["rebalancer_checkpoint_json"]:
            ledger = (
                load_ledger_from_jsonl_text(row["ledger_jsonl"])
                if row["ledger_jsonl"]
                else None
            )
            engine = ExecutionSafetyEngine(cfg, ledger=ledger)
            if ledger is not None and (
                ledger.intent_events
                or ledger.order_events
                or ledger.fill_events
                or ledger.funding_events
                or ledger.reconciliation_events
                or ledger.risk_state_events
            ):
                engine._rebuild_state_from_ledger()
                sync_engine_event_counter(engine)
            rebalancer = PortfolioRebalancer(
                plugin,
                engine=engine,
                filter_resolver=self.filter_resolver,
                initial_cash=tier_usdt,
                impact_bps=self.impact_bps,
                sink=ExecutionSinkKind.SHADOW_SIM,
            )
            rebalancer.restore(json.loads(row["rebalancer_checkpoint_json"]))
            ckpt_ns = max(cycle_ms * NS_PER_MS, engine._last_processing_ns + 1_000)
            observed = rebalancer.build_observed_snapshot(checkpoint_ns=ckpt_ns)
            engine.bootstrap_and_reconcile(checkpoint_ns=ckpt_ns, observed_snapshot=observed)
            # Recover cumulative slippage across all persisted days.
            cum_slip = sum(
                (st.slippage_usdt for st in rebalancer.daily_stats.values()),
                ZERO,
            )
            self._cum_slippage[cache_key] = cum_slip
        else:
            rebalancer = PortfolioRebalancer(
                plugin,
                filter_resolver=self.filter_resolver,
                initial_cash=tier_usdt,
                impact_bps=self.impact_bps,
                sink=ExecutionSinkKind.SHADOW_SIM,
                start_ms=cycle_ms,
                run_id=cfg.run_id,
            )
            self._cum_slippage[cache_key] = ZERO

        self._tier_rebalancers[cache_key] = rebalancer
        return rebalancer

    @staticmethod
    def _tier_from_row(data: Mapping[str, Any]) -> PortfolioTierSnapshotRecord:
        return tier_snapshot_from_row(data)

    @classmethod
    def _cycle_from_row(
        cls,
        data: Mapping[str, Any],
        tier_rows: Sequence[Mapping[str, Any]],
    ) -> PortfolioShadowCycleRecord:
        return portfolio_cycle_from_row(data, tier_rows)

    @contextmanager
    def _atomic_tier_write(self, manifest: CandidateManifestV2):
        """Transactionally guard SQLite write and evict mutated tier caches on rollback."""
        pkey = self._plugin_key(manifest)
        tier_keys = [
            (pkey, format_canonical_decimal(t) or str(t))
            for t in self.capital_tiers_usdt
        ]
        try:
            with self._write() as db:
                yield db
        except BaseException:
            for ck in tier_keys:
                self._tier_rebalancers.pop(ck, None)
                self._cum_slippage.pop(ck, None)
            raise

    def run_cycle(
        self,
        frame: CrossAssetFrameV2,
        *,
        marks: Mapping[str, Decimal | str | int] | None = None,
        atr_24h: Mapping[str, Decimal | str | int] | None = None,
        funding: Sequence[tuple[int, str, Decimal, Decimal]] = (),
    ) -> tuple[PortfolioShadowCycleRecord, ...]:
        """Evaluate every registered PortfolioPluginV2 once on frame and run all tiers in parallel."""
        require_contract(isinstance(frame, CrossAssetFrameV2), "INVALID_CROSS_ASSET_FRAME_V2")

        emitted: list[PortfolioShadowCycleRecord] = []
        utc_day = frame.cycle_ms // DAY_MS

        for manifest, plugin in self._plugins.values():
            with self._atomic_tier_write(manifest) as db:
                db.row_factory = sqlite3.Row
                existing = db.execute(
                    f"""SELECT * FROM {PORTFOLIO_SHADOW_CYCLES_TABLE}
                        WHERE strategy_id=? AND strategy_version=? AND spec_sha256=?
                          AND generation_id=? AND bar_cutoff_ms=? AND source_publication_sha256=?""",
                    (
                        manifest.strategy_id,
                        manifest.strategy_version,
                        manifest.spec_sha256,
                        frame.generation_id,
                        frame.bar_cutoff_ms,
                        frame.source_publication_sha256,
                    ),
                ).fetchone()
                if existing is not None:
                    t_rows = db.execute(
                        f"SELECT * FROM {PORTFOLIO_SHADOW_TIERS_TABLE} WHERE observation_id=?",
                        (existing["observation_id"],),
                    ).fetchall()
                    emitted.append(self._cycle_from_row(dict(existing), [dict(r) for r in t_rows]))
                    continue

                wm = db.execute(
                    f"""SELECT max(bar_cutoff_ms) AS max_cutoff, max(cycle_ms) AS max_cycle
                        FROM {PORTFOLIO_SHADOW_CYCLES_TABLE}
                        WHERE strategy_id=? AND strategy_version=? AND spec_sha256=?""",
                    (manifest.strategy_id, manifest.strategy_version, manifest.spec_sha256),
                ).fetchone()
                if wm is not None and wm["max_cutoff"] is not None:
                    require_contract(
                        frame.bar_cutoff_ms > int(wm["max_cutoff"])
                        and frame.cycle_ms >= int(wm["max_cycle"]),
                        "STALE_OR_OUT_OF_ORDER_FRAME",
                        f"{manifest.strategy_id} cutoff={frame.bar_cutoff_ms}<=watermark={wm['max_cutoff']}",
                    )

                prior_state = self._load_signal_state(db, manifest) or plugin.initial_state(
                    frame.cycle_ms
                )
                require_contract(
                    prior_state.symbol == PORTFOLIO_STATE_SYMBOL
                    and prior_state.spec_sha256 == manifest.spec_sha256,
                    "PORTFOLIO_STATE_IDENTITY_MISMATCH",
                )

                resolved_marks = _extract_marks_from_frame(frame, manifest.symbols, marks)
                resolved_atr = _estimate_atr_24h_from_frame(frame, manifest.symbols, atr_24h)
                filter_specs_map: dict[str, dict[str, Decimal]] = {}
                for sym in manifest.symbols:
                    eff = self.filter_resolver(sym, frame.bar_cutoff_ms)
                    if eff is not None:
                        filter_specs_map[sym] = {
                            "step_size": eff.lot_step,
                            "min_qty": eff.min_qty,
                            "min_notional": eff.min_notional,
                            "tick_size": eff.tick_size,
                            "min_notional_buffer": manifest.execution_profile.min_notional_buffer,
                        }

                # Evaluate plugin ONCE on identical frame for pure cross-tier signal parity.
                decision: PortfolioTargetDecisionV2 = plugin.evaluate_portfolio_v2(
                    frame,
                    state=prior_state,
                    positions=MappingProxyType({}),
                    equity_usdt=None,
                    filter_specs=filter_specs_map,
                )
                require_contract(
                    isinstance(decision, PortfolioTargetDecisionV2),
                    "INVALID_PORTFOLIO_DECISION",
                )
                next_state = decision.next_state or prior_state
                require_contract(
                    next_state.symbol == PORTFOLIO_STATE_SYMBOL
                    and next_state.strategy_id == manifest.strategy_id
                    and next_state.strategy_version == manifest.strategy_version
                    and next_state.spec_sha256 == manifest.spec_sha256
                    and next_state.state_version >= prior_state.state_version
                    and next_state.updated_ms >= prior_state.updated_ms
                    and next_state.updated_ms <= frame.cycle_ms,
                    "INVALID_NEXT_PORTFOLIO_STATE",
                )

                observation_id = canonical_sha256(
                    [
                        manifest.strategy_id,
                        manifest.strategy_version,
                        manifest.spec_sha256,
                        frame.generation_id,
                        frame.bar_cutoff_ms,
                        frame.cycle_ms,
                        frame.source_publication_sha256,
                    ]
                )
                weights_dict = {
                    s: format_canonical_decimal(w) or "0"
                    for s, w in sorted(decision.target_weights.items())
                }
                stops_dict = {
                    s: format_canonical_decimal(p) or "0"
                    for s, p in sorted(decision.catastrophe_stops.items())
                }
                target_weights_json = canonical_encode(weights_dict)
                catastrophe_stops_json = canonical_encode(stops_dict)
                gross_lev_str = format_canonical_decimal(decision.gross_leverage) or "0"

                cycle_fields: dict[str, Any] = {
                    "observation_id": observation_id,
                    "strategy_id": manifest.strategy_id,
                    "strategy_version": manifest.strategy_version,
                    "spec_sha256": manifest.spec_sha256,
                    "artifact_sha256": manifest.artifact_sha256,
                    "generation_id": frame.generation_id,
                    "cycle_ms": frame.cycle_ms,
                    "bar_cutoff_ms": frame.bar_cutoff_ms,
                    "utc_day": utc_day,
                    "observation_mode": SHADOW_OBSERVATION_MODE,
                    "target_weights_json": target_weights_json,
                    "catastrophe_stops_json": catastrophe_stops_json,
                    "gross_leverage": gross_lev_str,
                    "decision_sha256": decision.decision_sha256,
                    "state_sha256": next_state.state_sha256,
                    "source_publication_sha256": frame.source_publication_sha256,
                }
                cycle_payload_sha = compute_portfolio_cycle_payload_sha256(cycle_fields)

                # Persist shared signal StrategyStateV2 (symbol="PORTFOLIO").
                db.execute(
                    f"""INSERT INTO {PORTFOLIO_SHADOW_STATE_TABLE}
                        (strategy_id,strategy_version,spec_sha256,tier_key,state_version,
                         updated_ms,state_json,state_sha256,rebalancer_checkpoint_json,ledger_jsonl)
                        VALUES (?,?,?,'SIGNAL',?,?,?,?,NULL,NULL)
                        ON CONFLICT(strategy_id,strategy_version,spec_sha256,tier_key) DO UPDATE SET
                            state_version=excluded.state_version,
                            updated_ms=excluded.updated_ms,
                            state_json=excluded.state_json,
                            state_sha256=excluded.state_sha256""",
                    (
                        manifest.strategy_id,
                        manifest.strategy_version,
                        manifest.spec_sha256,
                        next_state.state_version,
                        next_state.updated_ms,
                        next_state.to_json(),
                        next_state.state_sha256,
                    ),
                )
                db.execute(
                    f"""INSERT INTO {PORTFOLIO_SHADOW_CYCLES_TABLE} (
                        observation_id,strategy_id,strategy_version,spec_sha256,artifact_sha256,
                        generation_id,cycle_ms,bar_cutoff_ms,utc_day,observation_mode,
                        target_weights_json,catastrophe_stops_json,gross_leverage,
                        decision_sha256,state_sha256,source_publication_sha256,payload_sha256
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        cycle_fields["observation_id"],
                        cycle_fields["strategy_id"],
                        cycle_fields["strategy_version"],
                        cycle_fields["spec_sha256"],
                        cycle_fields["artifact_sha256"],
                        cycle_fields["generation_id"],
                        cycle_fields["cycle_ms"],
                        cycle_fields["bar_cutoff_ms"],
                        cycle_fields["utc_day"],
                        cycle_fields["observation_mode"],
                        cycle_fields["target_weights_json"],
                        cycle_fields["catastrophe_stops_json"],
                        cycle_fields["gross_leverage"],
                        cycle_fields["decision_sha256"],
                        cycle_fields["state_sha256"],
                        cycle_fields["source_publication_sha256"],
                        cycle_payload_sha,
                    ),
                )

                tier_records: dict[str, PortfolioTierSnapshotRecord] = {}
                for tier_usdt in self.capital_tiers_usdt:
                    tier_label = format_canonical_decimal(tier_usdt) or str(tier_usdt)
                    rebalancer = self._get_or_restore_tier_rebalancer(
                        db,
                        manifest=manifest,
                        plugin=plugin,
                        tier_usdt=tier_usdt,
                        cycle_ms=frame.cycle_ms,
                    )
                    rebalancer.state = next_state
                    res = rebalancer.rebalance_decision(
                        decision,
                        marks=resolved_marks,
                        atr_24h=resolved_atr,
                        funding=funding,
                        now_ms=frame.cycle_ms,
                    )
                    cache_key = (self._plugin_key(manifest), tier_label)
                    cum_slip = self._cum_slippage.get(cache_key, ZERO) + res.slippage_usdt
                    self._cum_slippage[cache_key] = cum_slip

                    sup_by_sym: dict[str, int] = {}
                    sup_notional = ZERO
                    for idx_s, sev in enumerate(res.suppressed):
                        sup_by_sym[sev.symbol] = sup_by_sym.get(sev.symbol, 0) + 1
                        sup_notional += sev.raw_notional_usdt
                        ev_id = canonical_sha256(
                            [observation_id, tier_label, sev.symbol, sev.reason, idx_s]
                        )
                        db.execute(
                            f"""INSERT OR IGNORE INTO {PORTFOLIO_SHADOW_SUPPRESSED_TABLE} (
                                event_id,strategy_id,strategy_version,spec_sha256,tier_usdt,
                                cycle_ms,utc_day,symbol,target_weight,raw_qty,floored_qty,
                                raw_notional_usdt,floored_notional_usdt,min_notional_floor_usdt,
                                min_notional_buffer,reason,action
                            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (
                                ev_id,
                                manifest.strategy_id,
                                manifest.strategy_version,
                                manifest.spec_sha256,
                                tier_label,
                                frame.cycle_ms,
                                utc_day,
                                sev.symbol,
                                format_canonical_decimal(sev.target_weight) or "0",
                                format_canonical_decimal(sev.raw_qty) or "0",
                                format_canonical_decimal(sev.floored_qty) or "0",
                                format_canonical_decimal(sev.raw_notional_usdt) or "0",
                                format_canonical_decimal(sev.floored_notional_usdt) or "0",
                                format_canonical_decimal(sev.min_notional_floor_usdt) or "0",
                                format_canonical_decimal(sev.min_notional_buffer) or "1",
                                sev.reason,
                                sev.action,
                            ),
                        )

                    pos_dict = {
                        s: format_canonical_decimal(q) or "0"
                        for s, q in sorted(res.positions_after.items())
                    }
                    real_w_dict = {
                        s: format_canonical_decimal(w) or "0"
                        for s, w in sorted(res.realized_weights_after.items())
                    }
                    tier_fields: dict[str, Any] = {
                        "strategy_id": manifest.strategy_id,
                        "strategy_version": manifest.strategy_version,
                        "spec_sha256": manifest.spec_sha256,
                        "artifact_sha256": manifest.artifact_sha256,
                        "tier_usdt": tier_label,
                        "cycle_ms": frame.cycle_ms,
                        "bar_cutoff_ms": frame.bar_cutoff_ms,
                        "utc_day": utc_day,
                        "observation_id": observation_id,
                        "initial_equity_usdt": tier_label,
                        "equity_before_usdt": format_canonical_decimal(res.equity_before_usdt) or "0",
                        "equity_after_usdt": format_canonical_decimal(res.equity_after_usdt) or "0",
                        "cash_usdt": format_canonical_decimal(rebalancer.engine.cash) or "0",
                        "fees_usdt": format_canonical_decimal(res.fees_usdt) or "0",
                        "cumulative_fees_usdt": (
                            format_canonical_decimal(rebalancer.engine.total_fees_usdt) or "0"
                        ),
                        "slippage_usdt": format_canonical_decimal(res.slippage_usdt) or "0",
                        "cumulative_slippage_usdt": format_canonical_decimal(cum_slip) or "0",
                        "funding_usdt": format_canonical_decimal(res.funding_usdt) or "0",
                        "cumulative_funding_usdt": (
                            format_canonical_decimal(rebalancer.engine.total_funding_usdt) or "0"
                        ),
                        "turnover_usdt": format_canonical_decimal(res.turnover_usdt) or "0",
                        "orders_executed_count": len(res.executed_orders),
                        "suppressed_count": len(res.suppressed),
                        "suppressed_by_symbol_json": canonical_encode(dict(sorted(sup_by_sym.items()))),
                        "suppressed_notional_usdt": format_canonical_decimal(sup_notional) or "0",
                        "positions_json": canonical_encode(pos_dict),
                        "target_weights_json": target_weights_json,
                        "realized_weights_json": canonical_encode(real_w_dict),
                        "gross_leverage": format_canonical_decimal(res.gross_leverage_after) or "0",
                        "decision_sha256": decision.decision_sha256,
                        "state_sha256": next_state.state_sha256,
                    }
                    tier_payload_sha = compute_tier_snapshot_payload_sha256(tier_fields)
                    db.execute(
                        f"""INSERT INTO {PORTFOLIO_SHADOW_TIERS_TABLE} (
                            strategy_id,strategy_version,spec_sha256,artifact_sha256,tier_usdt,
                            cycle_ms,bar_cutoff_ms,utc_day,observation_id,
                            initial_equity_usdt,equity_before_usdt,equity_after_usdt,cash_usdt,
                            fees_usdt,cumulative_fees_usdt,slippage_usdt,cumulative_slippage_usdt,
                            funding_usdt,cumulative_funding_usdt,turnover_usdt,
                            orders_executed_count,suppressed_count,suppressed_by_symbol_json,
                            suppressed_notional_usdt,positions_json,target_weights_json,
                            realized_weights_json,gross_leverage,decision_sha256,state_sha256,
                            payload_sha256
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            tier_fields["strategy_id"],
                            tier_fields["strategy_version"],
                            tier_fields["spec_sha256"],
                            tier_fields["artifact_sha256"],
                            tier_fields["tier_usdt"],
                            tier_fields["cycle_ms"],
                            tier_fields["bar_cutoff_ms"],
                            tier_fields["utc_day"],
                            tier_fields["observation_id"],
                            tier_fields["initial_equity_usdt"],
                            tier_fields["equity_before_usdt"],
                            tier_fields["equity_after_usdt"],
                            tier_fields["cash_usdt"],
                            tier_fields["fees_usdt"],
                            tier_fields["cumulative_fees_usdt"],
                            tier_fields["slippage_usdt"],
                            tier_fields["cumulative_slippage_usdt"],
                            tier_fields["funding_usdt"],
                            tier_fields["cumulative_funding_usdt"],
                            tier_fields["turnover_usdt"],
                            tier_fields["orders_executed_count"],
                            tier_fields["suppressed_count"],
                            tier_fields["suppressed_by_symbol_json"],
                            tier_fields["suppressed_notional_usdt"],
                            tier_fields["positions_json"],
                            tier_fields["target_weights_json"],
                            tier_fields["realized_weights_json"],
                            tier_fields["gross_leverage"],
                            tier_fields["decision_sha256"],
                            tier_fields["state_sha256"],
                            tier_payload_sha,
                        ),
                    )
                    db.execute(
                        f"""INSERT INTO {PORTFOLIO_SHADOW_STATE_TABLE}
                            (strategy_id,strategy_version,spec_sha256,tier_key,state_version,
                             updated_ms,state_json,state_sha256,rebalancer_checkpoint_json,ledger_jsonl)
                            VALUES (?,?,?,?,?,?,?,?,?,?)
                            ON CONFLICT(strategy_id,strategy_version,spec_sha256,tier_key) DO UPDATE SET
                                state_version=excluded.state_version,
                                updated_ms=excluded.updated_ms,
                                state_json=excluded.state_json,
                                state_sha256=excluded.state_sha256,
                                rebalancer_checkpoint_json=excluded.rebalancer_checkpoint_json,
                                ledger_jsonl=excluded.ledger_jsonl""",
                        (
                            manifest.strategy_id,
                            manifest.strategy_version,
                            manifest.spec_sha256,
                            tier_label,
                            next_state.state_version,
                            next_state.updated_ms,
                            next_state.to_json(),
                            next_state.state_sha256,
                            canonical_encode(rebalancer.checkpoint()),
                            serialize_ledger_to_jsonl(rebalancer.engine.ledger),
                        ),
                    )
                    tier_records[tier_label] = self._tier_from_row(
                        {**tier_fields, "payload_sha256": tier_payload_sha}
                    )

                emitted.append(
                    PortfolioShadowCycleRecord(
                        observation_id=observation_id,
                        strategy_id=manifest.strategy_id,
                        strategy_version=manifest.strategy_version,
                        spec_sha256=manifest.spec_sha256,
                        artifact_sha256=manifest.artifact_sha256,
                        generation_id=frame.generation_id,
                        cycle_ms=frame.cycle_ms,
                        bar_cutoff_ms=frame.bar_cutoff_ms,
                        utc_day=utc_day,
                        observation_mode=SHADOW_OBSERVATION_MODE,
                        target_weights=MappingProxyType(weights_dict),
                        catastrophe_stops=MappingProxyType(stops_dict),
                        gross_leverage=gross_lev_str,
                        decision_sha256=decision.decision_sha256,
                        state_sha256=next_state.state_sha256,
                        source_publication_sha256=frame.source_publication_sha256,
                        payload_sha256=cycle_payload_sha,
                        tier_snapshots=MappingProxyType(tier_records),
                    )
                )
        return tuple(emitted)

    def list_portfolio_cycles(
        self,
        *,
        strategy_id: str | None = None,
        limit: int = 100,
    ) -> tuple[PortfolioShadowCycleRecord, ...]:
        require_exact_int(limit, "limit", minimum=1, maximum=1000)
        with self._read() as db:
            rows = db.execute(
                f"""SELECT * FROM {PORTFOLIO_SHADOW_CYCLES_TABLE}
                    WHERE (? IS NULL OR strategy_id=?)
                    ORDER BY cycle_ms DESC LIMIT ?""",
                (strategy_id, strategy_id, limit),
            ).fetchall()
            out: list[PortfolioShadowCycleRecord] = []
            for row in rows:
                t_rows = db.execute(
                    f"SELECT * FROM {PORTFOLIO_SHADOW_TIERS_TABLE} WHERE observation_id=?",
                    (row["observation_id"],),
                ).fetchall()
                out.append(self._cycle_from_row(dict(row), [dict(r) for r in t_rows]))
        return tuple(out)

    def list_tier_snapshots(
        self,
        *,
        strategy_id: str | None = None,
        tier_usdt: Decimal | str | None = None,
        limit: int = 500,
    ) -> tuple[PortfolioTierSnapshotRecord, ...]:
        require_exact_int(limit, "limit", minimum=1, maximum=5000)
        tier_str = (
            format_canonical_decimal(parse_strict_decimal(tier_usdt, "tier_usdt", positive=True))
            if tier_usdt is not None
            else None
        )
        with self._read() as db:
            rows = db.execute(
                f"""SELECT * FROM {PORTFOLIO_SHADOW_TIERS_TABLE}
                    WHERE (? IS NULL OR strategy_id=?) AND (? IS NULL OR tier_usdt=?)
                    ORDER BY cycle_ms DESC, tier_usdt ASC LIMIT ?""",
                (strategy_id, strategy_id, tier_str, tier_str, limit),
            ).fetchall()
        return tuple(self._tier_from_row(dict(r)) for r in rows)

    def list_suppressed_events(
        self,
        *,
        strategy_id: str | None = None,
        tier_usdt: Decimal | str | None = None,
        symbol: str | None = None,
        limit: int = 500,
    ) -> tuple[dict[str, Any], ...]:
        require_exact_int(limit, "limit", minimum=1, maximum=5000)
        tier_str = (
            format_canonical_decimal(parse_strict_decimal(tier_usdt, "tier_usdt", positive=True))
            if tier_usdt is not None
            else None
        )
        with self._read() as db:
            rows = db.execute(
                f"""SELECT * FROM {PORTFOLIO_SHADOW_SUPPRESSED_TABLE}
                    WHERE (? IS NULL OR strategy_id=?)
                      AND (? IS NULL OR tier_usdt=?)
                      AND (? IS NULL OR symbol=?)
                    ORDER BY cycle_ms DESC LIMIT ?""",
                (strategy_id, strategy_id, tier_str, tier_str, symbol, symbol, limit),
            ).fetchall()
        return tuple(dict(r) for r in rows)
