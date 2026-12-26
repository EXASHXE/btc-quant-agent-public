"""V2 replay state context, upfront input/PIT validation, funding/venue settlement, and reconciliation."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Any, Literal

import numpy as np
import pandas as pd

from .....studio.engine.intervals import RiskLog
from .....studio.engine.ledger import _CashJournal, _FundingIndex
from .....studio.engine.tape import PreparedMarketTape, prepare_market_tape
from ....dev_loader import DEV_CUTOFF_MS, HoldoutBoundaryError
from ....universe import (
    MAX_ACCOUNT_SLOT_PARTICIPATION,
    FeatureReadinessSnapshot,
    VenueSettlementSpec,
    VenueStatusRegistry,
    VenueStatusSnapshot,
    assert_dev_24_symbol,
    default_instrument_id,
    hard_ceiling_for_symbol,
)
from ..eval_harness import FIVE_MIN_MS, HOUR_MS, V2_BAR_FRAMES_MS, FundingLedgerV2
from .filters import first_slot_strictly_after
from .models import (
    V2_ENGINE_VERSION,
    V2_LEDGER_TOLERANCE_USDT,
    AsofMarketView,
    DecisionFn,
    FilledAccountState,
    MarginSnapshot,
    MarketRuleSchedule,
    ModelRef,
    PositionSnapshot,
    SafetyDecisionFn,
    SymbolMarginSchedule,
    TapeActionRecord,
    TargetOrderIntent,
    V2ReplayConfig,
    V2ReplayResult,
    _LazyCausalFrameMapping,
    _LazyCausalFundingMapping,
    _MutablePosition,
)


def _parse_strict_bool(val: Any) -> tuple[bool, bool]:
    if val is None:
        return False, False
    if isinstance(val, (bool, np.bool_)):
        return True, bool(val)
    return False, False


_DYNAMIC_CUTOFF = object()


def _settlement_key(sym: str, spec: VenueSettlementSpec) -> tuple[str, str, int, str]:
    return (sym, spec.instrument_id, int(spec.settlement_ms), spec.provenance_id)


class _V2ReplayContext:
    """Chronological state container and accounting/settlement ledger for one V2 replay."""

    __slots__ = (
        "_ceilings",
        "_default_inst_ids",
        "_f_missing_by_sym",
        "_f_ready_by_sym",
        "_has_venue_settlements",
        "_is_simple_active_venue",
        "_simple_pit",
        "_static_funding_cutoff",
        "attempt_rows",
        "auth_start",
        "cash_usdt",
        "certification_valid",
        "close_reserve_bp",
        "cohort_seq",
        "config",
        "consumed_settlements",
        "cost_rate",
        "cum_fees",
        "cum_funding",
        "cum_realized_px_pnl",
        "cum_settlement_pnl",
        "cum_turnover",
        "decide",
        "end_cap",
        "episode_rows",
        "episode_seq",
        "event_cash_deltas",
        "event_seq",
        "exec_verif_status",
        "explicit_dec_set",
        "fill_rows",
        "fill_signed_deltas",
        "funding_by_symbol",
        "funding_cash_journal",
        "funding_checks",
        "funding_rows",
        "hourly_mtm_rows",
        "intent_rows",
        "last_slot",
        "liquidation_or_safety_breached",
        "m_scheds",
        "mark_idx_by_sym",
        "max_adverse_dd_usdt",
        "min_adverse_equity",
        "min_maint_headroom",
        "model_ref",
        "omit_mask",
        "omitted_cohorts_local",
        "peak_equity",
        "peak_init_margin",
        "peak_leverage",
        "pending_intents",
        "perp_idx_by_sym",
        "pit_malformed_syms",
        "pit_status_by_symbol",
        "pit_tables",
        "policy_fill_cash_usdt",
        "positions",
        "prev_hour_equity",
        "r_sched",
        "rejection_rows",
        "replay_valid",
        "retry_clock",
        "retry_symbols",
        "risk_5m_rows",
        "safety_decide",
        "safety_unverified",
        "seen_rejections",
        "settled_funding_ids",
        "settlement_cash_journal",
        "settlement_rows",
        "slot_grid",
        "start_slot",
        "symbols",
        "tape",
        "tape_by_slot",
        "tape_records",
        "tape_replay_actions",
        "tape_seq",
        "unpriceable_invalid",
        "v_reg",
        "valid_funding_by_sym",
        "valid_m_scheds",
        "violations",
    )

    def __init__(
        self,
        config: V2ReplayConfig,
        *,
        raw_5m_perp_by_symbol: Mapping[str, pd.DataFrame],
        raw_5m_mark_by_symbol: Mapping[str, pd.DataFrame],
        funding_by_symbol: Mapping[str, FundingLedgerV2],
        decide: DecisionFn,
        safety_decide: SafetyDecisionFn | None = None,
        model_ref: ModelRef | None = None,
        venue_registry: VenueStatusRegistry | None = None,
        rule_schedule: MarketRuleSchedule | None = None,
        margin_schedules: Mapping[str, SymbolMarginSchedule] | None = None,
        pit_status_by_symbol: Mapping[str, pd.DataFrame] | None = None,
        prepared_tape: PreparedMarketTape | None = None,
        decision_timestamps_ms: Sequence[int] | None = None,
        omitted_cohorts_mask: frozenset[str] | None = None,
        tape_replay_actions: Sequence[TapeActionRecord] | None = None,
    ) -> None:
        self.config = config
        self.v_reg = venue_registry if venue_registry is not None else VenueStatusRegistry()
        self.r_sched = rule_schedule if rule_schedule is not None else MarketRuleSchedule()
        self.m_scheds = dict(margin_schedules or {})
        self.omit_mask = frozenset(omitted_cohorts_mask or ())
        self.funding_by_symbol = funding_by_symbol
        self.decide = decide
        self.safety_decide = safety_decide
        self.model_ref = model_ref
        self.pit_status_by_symbol = pit_status_by_symbol
        self.tape_replay_actions = tape_replay_actions

        # Validate symbols strictly in DEV_24_SYMBOLS (never HYPEUSDT).
        self.symbols = sorted(raw_5m_perp_by_symbol.keys())
        for sym in self.symbols:
            assert_dev_24_symbol(sym)
        for sym in raw_5m_mark_by_symbol:
            assert_dev_24_symbol(sym)
        for sym in funding_by_symbol:
            assert_dev_24_symbol(sym)

        self.tape = prepared_tape or prepare_market_tape(
            raw_5m_perp_by_symbol=raw_5m_perp_by_symbol,
            raw_5m_mark_by_symbol=raw_5m_mark_by_symbol,
        )
        self.tape._check(raw_5m_perp_by_symbol, raw_5m_mark_by_symbol)
        for frame in config.expose_frames:
            if frame not in V2_BAR_FRAMES_MS:
                raise ValueError(f"Unsupported target_frame={frame!r}")
        self.perp_idx_by_sym: dict[str, Any] = {}
        self.mark_idx_by_sym: dict[str, Any] = {}

        self.violations: list[dict[str, Any]] = []
        self.replay_valid = True
        self.certification_valid = True
        self.unpriceable_invalid = False
        self.safety_unverified = False
        self.exec_verif_status = (
            "ECONOMIC_CONTINUOUS" if config.account_mode == "ECONOMIC" else "EXACT_HISTORICAL"
        )

        # Hard finite positive <= 1% participation ceiling validation in config.
        try:
            cfg_part = float(config.max_account_slot_participation)
        except (TypeError, ValueError):
            cfg_part = float("nan")
        if not math.isfinite(cfg_part) or cfg_part <= 0.0 or cfg_part > MAX_ACCOUNT_SLOT_PARTICIPATION + 1e-15:
            self.replay_valid = False
            self.certification_valid = False
            self.violations.append(
                {
                    "timestamp_ms": int(config.authorized_start_ms),
                    "symbol": "*",
                    "code": "INVALID_PARTICIPATION_CEILING",
                    "detail": (
                        f"max_account_slot_participation={config.max_account_slot_participation!r} "
                        f"violates hard finite positive ceiling <= {MAX_ACCOUNT_SLOT_PARTICIPATION}"
                    ),
                }
            )

        for sym in self.symbols:
            if ("perp", sym) in self.tape._mismatches:
                self.replay_valid = False
                self.certification_valid = False
                self.violations.append(
                    {
                        "timestamp_ms": int(config.authorized_start_ms),
                        "symbol": sym,
                        "code": "SOURCE_SYMBOL_MISMATCH",
                        "detail": f"raw_5m_perp_by_symbol[{sym!r}] contains mismatched symbol rows",
                    }
                )
            _p_df, p_idx, p_anom = self.tape._tables["perp", sym]
            for oms, detail in p_anom:
                self.replay_valid = False
                self.certification_valid = False
                self.violations.append(
                    {"timestamp_ms": oms, "symbol": sym, "code": "RAW_BAR_CLOCK_INCONSISTENCY", "detail": detail}
                )
            self.perp_idx_by_sym[sym] = p_idx
            if ("mark", sym) in self.tape._mismatches:
                self.replay_valid = False
                self.certification_valid = False
                self.violations.append(
                    {
                        "timestamp_ms": int(config.authorized_start_ms),
                        "symbol": sym,
                        "code": "SOURCE_SYMBOL_MISMATCH",
                        "detail": f"raw_5m_mark_by_symbol[{sym!r}] contains mismatched symbol rows",
                    }
                )
            _m_df, m_idx, m_anom = self.tape._tables["mark", sym]
            for oms, detail in m_anom:
                self.replay_valid = False
                self.certification_valid = False
                self.violations.append(
                    {"timestamp_ms": oms, "symbol": sym, "code": "RAW_BAR_CLOCK_INCONSISTENCY", "detail": detail}
                )
            self.mark_idx_by_sym[sym] = m_idx

        # Bind funding ledgers and margin schedules strictly to their account symbol key.
        self.valid_funding_by_sym: dict[str, FundingLedgerV2] = {}
        for sym, led in funding_by_symbol.items():
            led_ok = True
            if str(led.symbol) != sym:
                led_ok = False
                self.replay_valid = False
                self.certification_valid = False
                self.violations.append(
                    {
                        "timestamp_ms": int(config.authorized_start_ms),
                        "symbol": sym,
                        "code": "FUNDING_SYMBOL_MISMATCH",
                        "detail": f"funding_by_symbol[{sym!r}] bound to FundingLedgerV2(symbol={led.symbol!r})",
                    }
                )
            if led.coverage_spec is not None and str(led.coverage_spec.symbol) != sym:
                led_ok = False
                self.replay_valid = False
                self.certification_valid = False
                self.violations.append(
                    {
                        "timestamp_ms": int(config.authorized_start_ms),
                        "symbol": sym,
                        "code": "FUNDING_COVERAGE_SYMBOL_MISMATCH",
                        "detail": (
                            f"funding_by_symbol[{sym!r}] coverage_spec.symbol="
                            f"{led.coverage_spec.symbol!r} != {sym!r}"
                        ),
                    }
                )
            if not led.df.empty and "symbol" in led.df.columns and bool((led.df["symbol"].astype(str) != sym).any()):
                led_ok = False
                self.replay_valid = False
                self.certification_valid = False
                self.violations.append(
                    {
                        "timestamp_ms": int(config.authorized_start_ms),
                        "symbol": sym,
                        "code": "FUNDING_ROW_SYMBOL_MISMATCH",
                        "detail": f"funding_by_symbol[{sym!r}] contains rows for another symbol",
                    }
                )
            if led_ok:
                self.valid_funding_by_sym[sym] = led

        self.valid_m_scheds: dict[str, SymbolMarginSchedule] = {}
        for sym, sched in self.m_scheds.items():
            if str(sched.symbol) != sym:
                self.safety_unverified = True
                self.replay_valid = False
                self.certification_valid = False
                self.violations.append(
                    {
                        "timestamp_ms": int(config.authorized_start_ms),
                        "symbol": sym,
                        "code": "MARGIN_SCHEDULE_SYMBOL_MISMATCH",
                        "detail": f"margin_schedules[{sym!r}] bound to SymbolMarginSchedule(symbol={sched.symbol!r})",
                    }
                )
            else:
                self.valid_m_scheds[sym] = sched

        # Validate optional model envelope upfront (fail closed if impossible timing envelope).
        if model_ref is not None:
            env_ok, env_reasons = model_ref.validate_envelope()
            if not env_ok:
                self.replay_valid = False
                self.certification_valid = False
                for r in env_reasons:
                    self.violations.append(
                        {
                            "timestamp_ms": int(config.authorized_start_ms),
                            "symbol": "*",
                            "code": "MODEL_ENVELOPE_INVALID",
                            "detail": r,
                        }
                    )

        # Build exact calendar 5m grid [start_slot, last_admissible_slot] rounding start UP to >= authorized_start_ms.
        self.auth_start = int(config.authorized_start_ms)
        self.end_cap = min(int(config.authorized_end_ms), DEV_CUTOFF_MS)
        self.start_slot = ((self.auth_start + FIVE_MIN_MS - 1) // FIVE_MIN_MS) * FIVE_MIN_MS
        self.last_slot = ((self.end_cap - 1) // FIVE_MIN_MS) * FIVE_MIN_MS
        # Exclude any 5m bar whose completion/availability reaches >= DEV_CUTOFF_MS (e.g. 23:55 Apr 30).
        while self.last_slot >= self.start_slot and (self.last_slot + FIVE_MIN_MS) >= DEV_CUTOFF_MS:
            self.last_slot -= FIVE_MIN_MS
        if self.last_slot >= self.start_slot and (self.last_slot + FIVE_MIN_MS) > self.end_cap:
            self.last_slot -= FIVE_MIN_MS

        self.slot_grid: range | list[int] = (
            range(self.start_slot, self.last_slot + FIVE_MIN_MS, FIVE_MIN_MS)
            if self.last_slot >= self.start_slot
            else []
        )
        self.explicit_dec_set: set[int] | None = None
        if decision_timestamps_ms is not None:
            self.explicit_dec_set = set()
            for t_d in decision_timestamps_ms:
                t_di = int(t_d)
                if t_di >= DEV_CUTOFF_MS:
                    raise HoldoutBoundaryError(
                        f"Explicit decision_ms={t_di} >= DEV_CUTOFF_MS={DEV_CUTOFF_MS}"
                    )
                if t_di >= self.auth_start:
                    self.explicit_dec_set.add(t_di)

        # Index optional PIT status tables (strictly < W, mandatory columns & strict booleans validated).
        self.pit_tables: dict[str, pd.DataFrame] = {}
        self.pit_malformed_syms: set[str] = set()
        if pit_status_by_symbol is not None:
            self._init_pit_tables(pit_status_by_symbol)

        # Chronological account state (accounting journal separated from released policy-visible ledger).
        self.cash_usdt = float(config.initial_capital_usdt)
        self.policy_fill_cash_usdt = float(config.initial_capital_usdt)
        self.funding_cash_journal = _CashJournal()
        self.settlement_cash_journal = _CashJournal()
        self.consumed_settlements: set[tuple[str, str, int, str]] = set()
        self.cum_realized_px_pnl = 0.0
        self.cum_settlement_pnl = 0.0
        self.cum_funding = 0.0
        self.cum_fees = 0.0
        self.cum_turnover = 0.0
        self.event_cash_deltas: list[float] = []
        self.fill_signed_deltas: dict[str, float] = {sym: 0.0 for sym in self.symbols}

        self.positions: dict[str, _MutablePosition] = {
            sym: _MutablePosition(
                sym, default_instrument_id(sym), self.r_sched.multiplier_for(sym, self.start_slot)
            )
            for sym in self.symbols
        }
        self.settled_funding_ids: dict[str, set[str]] = {sym: set() for sym in self.symbols}
        self.pending_intents: list[tuple[int, TargetOrderIntent]] = []
        self.omitted_cohorts_local: set[str] = set(self.omit_mask)

        # Audit logs.
        self.intent_rows: list[dict[str, Any]] = []
        self.attempt_rows: list[dict[str, Any]] = []
        self.rejection_rows: list[dict[str, Any]] = []
        self.fill_rows: list[dict[str, Any]] = []
        self.funding_rows: list[dict[str, Any]] = []
        self.settlement_rows: list[dict[str, Any]] = []
        self.episode_rows: list[dict[str, Any]] = []
        self.risk_5m_rows = RiskLog(len(self.slot_grid), config.account_id, self.tape._risk_sink)
        self.hourly_mtm_rows: list[dict[str, Any]] = []
        self.tape_records: list[TapeActionRecord] = []

        self.event_seq = 0
        self.episode_seq = 0
        self.cohort_seq = 0
        self.tape_seq = 0
        self.close_reserve_bp = config.effective_close_reserve_bp()
        self.cost_rate = float(config.cost_bp_per_side) / 10_000.0

        # Group tape replay actions by decision_ms if replaying E's frozen tape (G/O arms).
        self.tape_by_slot: dict[int, list[TapeActionRecord]] = {}
        if tape_replay_actions is not None:
            for act in tape_replay_actions:
                s_open = first_slot_strictly_after(act.release_ms)
                self.tape_by_slot.setdefault(s_open, []).append(act)

        self.funding_checks = {
            sym: _FundingIndex(led, self.end_cap - 1, int(config.funding_boundary_shift_ms))
            if type(led) is FundingLedgerV2
            else led
            for sym, led in self.valid_funding_by_sym.items()
        }

        # Precompute immutable per-replay venue / ceiling / PIT fast-path flags.
        is_std_vreg = type(self.v_reg) is VenueStatusRegistry
        self._has_venue_settlements = not (is_std_vreg and not self.v_reg._settlements_by_symbol)
        self._is_simple_active_venue = (
            is_std_vreg
            and not self.v_reg._events_by_symbol
            and not self.v_reg._settlements_by_symbol
            and self.v_reg._default_status == "ACTIVE"
        )
        self._ceilings: dict[str, int | None] = {
            sym: hard_ceiling_for_symbol(sym) for sym in self.symbols
        }
        self._default_inst_ids: dict[str, str] = {
            sym: default_instrument_id(sym) for sym in self.symbols
        }
        self._static_funding_cutoff: dict[str, Any] = {}
        for sym in self.symbols:
            if (
                is_std_vreg
                and not self.v_reg._settlements_by_symbol.get(sym)
                and not self.v_reg._events_by_symbol.get(sym)
            ):
                ceil = self._ceilings[sym]
                self._static_funding_cutoff[sym] = int(ceil) if ceil is not None else None
            else:
                self._static_funding_cutoff[sym] = _DYNAMIC_CUTOFF
        self._simple_pit = self.pit_status_by_symbol is None
        self._f_ready_by_sym: dict[str, bool] = {}
        self._f_missing_by_sym: dict[str, tuple[str, ...]] = {}
        for sym in self.symbols:
            f_led = self.valid_funding_by_sym.get(sym)
            f_ready = bool(f_led is not None and f_led.audit.feature_release_verified)
            self._f_ready_by_sym[sym] = f_ready
            self._f_missing_by_sym[sym] = () if f_ready else ("funding_signal_unverified",)

        # Opt-in retries belong to this live account, never the shared policy or
        # frozen attribution tape. Legal lot/minimum skips are not rejections.
        self.retry_clock = getattr(decide, "retry_clock_ms", 0) if tape_replay_actions is None else 0
        self.retry_symbols: set[str] = set()
        self.seen_rejections = 0

        # Risk & drawdown tracking.
        self.peak_equity = float(config.initial_capital_usdt)
        self.min_adverse_equity = float(config.initial_capital_usdt)
        self.min_maint_headroom = float(config.initial_capital_usdt)
        self.peak_init_margin = 0.0
        self.peak_leverage = 0.0
        self.max_adverse_dd_usdt = 0.0
        self.liquidation_or_safety_breached = False
        self.prev_hour_equity = float(config.initial_capital_usdt)

    def _init_pit_tables(self, pit_status_by_symbol: Mapping[str, pd.DataFrame]) -> None:
        auth_start = self.auth_start
        for sym, pdf in pit_status_by_symbol.items():
            if not pdf.empty and "symbol" in pdf.columns and bool((pdf["symbol"].dropna().astype(str) != sym).any()):
                self.replay_valid = False
                self.certification_valid = False
                self.violations.append(
                    {
                        "timestamp_ms": auth_start,
                        "symbol": sym,
                        "code": "SOURCE_SYMBOL_MISMATCH",
                        "detail": f"pit_status_by_symbol[{sym!r}] contains mismatched symbol rows",
                    }
                )
            if pdf.empty:
                self.pit_malformed_syms.add(sym)
                self.replay_valid = False
                self.certification_valid = False
                self.violations.append(
                    {
                        "timestamp_ms": auth_start,
                        "symbol": sym,
                        "code": "MALFORMED_PIT_STATUS",
                        "detail": f"pit_status_by_symbol[{sym!r}] is empty",
                    }
                )
                continue
            if "available_ms" not in pdf.columns:
                self.pit_malformed_syms.add(sym)
                self.replay_valid = False
                self.certification_valid = False
                self.violations.append(
                    {
                        "timestamp_ms": auth_start,
                        "symbol": sym,
                        "code": "MALFORMED_PIT_STATUS",
                        "detail": f"pit_status_by_symbol[{sym!r}] missing mandatory 'available_ms' column",
                    }
                )
                continue
            av_raw = pd.to_numeric(pdf["available_ms"], errors="coerce")
            if bool(av_raw.isna().any()) or not bool(np.all(np.isfinite(av_raw.to_numpy(dtype="float64")))):
                self.pit_malformed_syms.add(sym)
                self.replay_valid = False
                self.certification_valid = False
                self.violations.append(
                    {
                        "timestamp_ms": auth_start,
                        "symbol": sym,
                        "code": "MALFORMED_PIT_STATUS",
                        "detail": f"pit_status_by_symbol[{sym!r}] contains null or non-finite available_ms",
                    }
                )
                continue
            if int(av_raw.max()) >= DEV_CUTOFF_MS:
                raise HoldoutBoundaryError(f"pit_status[{sym}] has available_ms >= W")

            status_cols = [c for c in ("venue_tradable", "tradable") if c in pdf.columns]
            if not status_cols:
                self.pit_malformed_syms.add(sym)
                self.replay_valid = False
                self.certification_valid = False
                self.violations.append(
                    {
                        "timestamp_ms": auth_start,
                        "symbol": sym,
                        "code": "MALFORMED_PIT_STATUS",
                        "detail": f"pit_status_by_symbol[{sym!r}] missing mandatory 'venue_tradable'/'tradable' column",
                    }
                )
                continue
            # Preserve all rows (NEVER drop NaN/malformed rows, so earlier stale True rows cannot override!).
            bad_status_rows = False
            for scol in status_cols:
                for val in pdf[scol].tolist():
                    ok_b, _ = _parse_strict_bool(val)
                    if not ok_b:
                        bad_status_rows = True
                        break
                if bad_status_rows:
                    break
            if bad_status_rows:
                self.replay_valid = False
                self.certification_valid = False
                self.violations.append(
                    {
                        "timestamp_ms": auth_start,
                        "symbol": sym,
                        "code": "MALFORMED_PIT_STATUS",
                        "detail": (
                            f"pit_status_by_symbol[{sym!r}] contains missing or non-boolean "
                            f"mandatory status in {status_cols}"
                        ),
                    }
                )
            p_sorted = pdf.copy()
            p_sorted["available_ms"] = av_raw.astype("int64")
            self.pit_tables[sym] = p_sorted.sort_values("available_ms", kind="mergesort").reset_index(drop=True)

    def next_event_id(self, prefix: str) -> str:
        self.event_seq += 1
        return f"{self.config.run_id}:{self.config.account_id}:{prefix}:{self.event_seq}"

    def record_violation(
        self, ts_ms: int, sym: str, code: str, detail: str, *, fatal: bool = True
    ) -> None:
        self.violations.append(
            {"timestamp_ms": int(ts_ms), "symbol": sym, "code": code, "detail": detail}
        )
        if fatal:
            self.replay_valid = False
            self.certification_valid = False

    def pit_status_at(self, sym: str, asof_ms: int) -> tuple[bool, str, FeatureReadinessSnapshot]:
        if self.pit_status_by_symbol is not None and (
            sym in self.pit_malformed_syms or sym not in self.pit_tables or self.pit_tables[sym].empty
        ):
            reason_m = "malformed_pit_status" if sym in self.pit_malformed_syms else "missing_pit_status"
            return (
                False,
                reason_m,
                FeatureReadinessSnapshot(
                    symbol=sym,
                    asof_ms=asof_ms,
                    perp_bar_ready=False,
                    oi_ready=False,
                    spot_ready=False,
                    mark_ready=False,
                    funding_signal_ready=False,
                    missing_optional_features=("perp", "oi", "spot", "mark", "funding"),
                ),
            )
        pdf = self.pit_tables.get(sym)
        if pdf is None or pdf.empty:
            has_p = self.perp_idx_by_sym[sym].ready(asof_ms)
            has_m = self.mark_idx_by_sym[sym].ready(asof_ms)
            f_led = self.valid_funding_by_sym.get(sym)
            f_ready = bool(f_led is not None and f_led.audit.feature_release_verified)
            missing: list[str] = []
            if not f_ready:
                missing.append("funding_signal_unverified")
            return (
                True,
                "active",
                FeatureReadinessSnapshot(
                    symbol=sym,
                    asof_ms=asof_ms,
                    perp_bar_ready=has_p,
                    oi_ready=False,
                    spot_ready=False,
                    mark_ready=has_m,
                    funding_signal_ready=f_ready,
                    missing_optional_features=tuple(missing),
                ),
            )
        times = pdf["available_ms"].to_numpy()
        stop = times.searchsorted(asof_ms, side="right")
        if not stop:
            return (
                False,
                "pre_listing",
                FeatureReadinessSnapshot(
                    symbol=sym,
                    asof_ms=asof_ms,
                    perp_bar_ready=False,
                    oi_ready=False,
                    spot_ready=False,
                    mark_ready=False,
                    funding_signal_ready=False,
                    missing_optional_features=("perp", "oi", "spot", "mark", "funding"),
                ),
            )
        # Evaluate ALL rows at the latest available_ms (fail closed on NaN/non-bool/conflict).
        latest_av = int(times[stop - 1])
        latest_rows = pdf.iloc[times.searchsorted(latest_av) : stop]
        status_cols = [c for c in ("venue_tradable", "tradable") if c in latest_rows.columns]
        if not status_cols:
            v_ok = False
            v_reason = "missing_pit_tradable_field"
        else:
            v_ok = True
            v_reason = "active"
            for row_d in latest_rows.to_dict(orient="records"):
                row_reason_raw = row_d.get("venue_reason", row_d.get("reason"))
                row_reason = (
                    str(row_reason_raw)
                    if row_reason_raw is not None and not pd.isna(row_reason_raw) and str(row_reason_raw)
                    else "pit_untradable"
                )
                for scol in status_cols:
                    ok_b, val_b = _parse_strict_bool(row_d.get(scol))
                    if not ok_b:
                        v_ok = False
                        v_reason = f"malformed_or_missing_pit_{scol}"
                        break
                    if not val_b:
                        v_ok = False
                        v_reason = row_reason
                if not v_ok:
                    break
        last = latest_rows.iloc[-1]
        _, oi_r = _parse_strict_bool(last.get("oi_ready", False))
        _, sp_r = _parse_strict_bool(last.get("spot_ready", False))
        mk_ok, mk_r = _parse_strict_bool(last.get("mark_ready", True))
        mk_r = mk_ok and mk_r
        f_led = self.valid_funding_by_sym.get(sym)
        f_r = bool(f_led is not None and f_led.audit.feature_release_verified)
        miss_list: list[str] = []
        if not oi_r:
            miss_list.append("oi")
        if not sp_r:
            miss_list.append("spot")
        if not mk_r:
            miss_list.append("mark")
        if not f_r:
            miss_list.append("funding")
        return (
            v_ok,
            v_reason,
            FeatureReadinessSnapshot(
                symbol=sym,
                asof_ms=asof_ms,
                perp_bar_ready=True,
                oi_ready=oi_r,
                spot_ready=sp_r,
                mark_ready=mk_r,
                funding_signal_ready=f_r,
                missing_optional_features=tuple(miss_list),
            ),
        )

    def latest_known_close(self, sym: str, asof_ms: int) -> float | None:
        return self.perp_idx_by_sym[sym].price(asof_ms)

    def latest_known_mark_close(self, sym: str, asof_ms: int) -> float | None:
        return self.mark_idx_by_sym[sym].price(asof_ms) or self.latest_known_close(sym, asof_ms)

    def causal_released_mark_for_position(
        self, sym: str, pos: _MutablePosition, asof_ms: int
    ) -> float:
        """Strictly causal mark for policy-visible state (NEVER falls back to raw accounting mark)."""
        rel_mk = self.latest_known_mark_close(sym, asof_ms)
        if rel_mk is not None:
            return float(rel_mk)
        if pos.last_fill_price > 0.0:
            return float(pos.last_fill_price)
        return float(pos.avg_entry_price)

    def policy_visible_cash_at(self, asof_ms: int) -> float:
        """Causal released cash balance visible to policy callbacks at <= asof_ms."""
        return float(
            self.policy_fill_cash_usdt
            + self.funding_cash_journal.released(asof_ms)
            + self.settlement_cash_journal.released(asof_ms)
        )

    def unreleased_positive_credits_at(self, asof_ms: int) -> float:
        return self.funding_cash_journal.withheld(asof_ms) + self.settlement_cash_journal.withheld(
            asof_ms
        )

    def build_asof_and_state(self, decision_ms: int) -> tuple[AsofMarketView, FilledAccountState]:
        def visible(sym: str, fr: str | None = None) -> pd.DataFrame:
            return self.tape._frame(sym, fr).visible(decision_ms)

        bars_5m_view = _LazyCausalFrameMapping(self.symbols, visible)
        frames_view = MappingProxyType(
            {
                fr: _LazyCausalFrameMapping(self.symbols, lambda sym, f=fr: visible(sym, f))
                for fr in self.config.expose_frames
            }
        )
        ref_prices: dict[str, float] = {}
        venue_snaps: dict[str, VenueStatusSnapshot] = {}
        feat_snaps: dict[str, FeatureReadinessSnapshot] = {}
        fund_feats = _LazyCausalFundingMapping(
            self.symbols,
            lambda sym: self.valid_funding_by_sym[sym].visible_funding_features(decision_ms).copy()
            if sym in self.valid_funding_by_sym
            else pd.DataFrame(),
        )

        pos_snaps: dict[str, PositionSnapshot] = {}
        total_unrealized = 0.0
        total_gross = 0.0
        total_im = 0.0
        total_mm = 0.0
        total_res = 0.0

        simple_venue_pit = self._is_simple_active_venue and self._simple_pit
        res_rate = self.close_reserve_bp / 10_000.0

        for sym in self.symbols:
            rp = self.latest_known_close(sym, decision_ms)
            if rp is not None:
                ref_prices[sym] = rp
            if simple_venue_pit:
                venue_snaps[sym] = VenueStatusSnapshot(
                    symbol=sym,
                    instrument_id=self._default_inst_ids[sym],
                    query_ms=decision_ms,
                    asof_ms=decision_ms,
                    status="ACTIVE",
                    venue_tradable=True,
                    notice_active=False,
                    unwind_deadline_ms=None,
                    hard_ceiling_vetoed=False,
                    reason="active",
                    published_ms=None,
                )
                feat_snaps[sym] = FeatureReadinessSnapshot(
                    symbol=sym,
                    asof_ms=decision_ms,
                    perp_bar_ready=self.perp_idx_by_sym[sym].ready(decision_ms),
                    oi_ready=False,
                    spot_ready=False,
                    mark_ready=self.mark_idx_by_sym[sym].ready(decision_ms),
                    funding_signal_ready=self._f_ready_by_sym[sym],
                    missing_optional_features=self._f_missing_by_sym[sym],
                )
            else:
                # Combine published venue registry status and PIT venue status at decision_ms (no ceiling signal!).
                reg_snap = self.v_reg.status_at(sym, decision_ms, asof_ms=decision_ms, check_ceiling=False)
                pit_dec_ok, pit_dec_reason, f_snap = self.pit_status_at(sym, decision_ms)
                if not pit_dec_ok and reg_snap.venue_tradable:
                    venue_snaps[sym] = VenueStatusSnapshot(
                        symbol=reg_snap.symbol,
                        instrument_id=reg_snap.instrument_id,
                        query_ms=reg_snap.query_ms,
                        asof_ms=reg_snap.asof_ms,
                        status=reg_snap.status,
                        venue_tradable=False,
                        notice_active=reg_snap.notice_active,
                        unwind_deadline_ms=reg_snap.unwind_deadline_ms,
                        hard_ceiling_vetoed=reg_snap.hard_ceiling_vetoed,
                        reason=f"pit:{pit_dec_reason}",
                        published_ms=reg_snap.published_ms,
                    )
                else:
                    venue_snaps[sym] = reg_snap
                feat_snaps[sym] = f_snap
            pos = self.positions[sym]
            if abs(pos.qty) > 1e-12:
                mk = self.causal_released_mark_for_position(sym, pos, decision_ms)
                unr = pos.qty * pos.multiplier * (mk - pos.avg_entry_price)
                notional = abs(pos.qty) * pos.multiplier * mk
                total_unrealized += unr
                total_gross += notional
                total_res += notional * res_rate
                ms = self.valid_m_scheds.get(sym)
                if ms is not None and ms.is_effective_at(decision_ms):
                    im, mm, _ = ms.worst_tier_margin(notional)
                    total_im += im
                    total_mm += mm
                age_ms = (
                    max(0, decision_ms - pos.spell_start_ms)
                    if pos.spell_start_ms is not None
                    else 0
                )
                pos_snaps[sym] = PositionSnapshot(
                    symbol=sym,
                    instrument_id=pos.instrument_id,
                    signed_units=float(pos.qty),
                    avg_entry_price=float(pos.avg_entry_price),
                    multiplier=float(pos.multiplier),
                    asof_mark_price=float(mk),
                    unrealized_pnl_usdt=float(unr),
                    continuous_exposure_start_ms=pos.spell_start_ms,
                    exposure_age_ms=int(age_ms),
                    role=pos.role,
                    cohort_id=pos.cohort_id,
                )

        # Strictly causal policy-visible cash: ONLY fills + released funding + published settlements.
        # Unreleased funding/settlement amounts are NEVER leaked into pending/unreleased callback fields.
        vis_cash = self.policy_visible_cash_at(decision_ms)
        confirmed_cash = vis_cash
        usable_cash = vis_cash
        eq_vis = float(usable_cash + total_unrealized)
        m_snap = MarginSnapshot(
            asof_ms=decision_ms,
            equity_usdt=eq_vis,
            confirmed_cash_usdt=confirmed_cash,
            usable_cash_usdt=usable_cash,
            gross_notional_usdt=float(total_gross),
            init_margin_usdt=float(total_im),
            maint_margin_usdt=float(total_mm),
            close_reserve_usdt=float(total_res),
            maint_headroom_usdt=float(eq_vis - (total_mm + total_res)),
            leverage=float(total_gross / max(eq_vis, 1e-9)) if total_gross > 0.0 else 0.0,
        )
        asof_view = AsofMarketView(
            decision_ms=decision_ms,
            authorized_end_ms=self.end_cap,
            bars_5m=bars_5m_view,
            bars_by_frame=frames_view,
            reference_prices=ref_prices,
            venue_status=venue_snaps,
            feature_readiness=feat_snaps,
            funding_features=fund_feats,
        )
        state = FilledAccountState(
            run_id=self.config.run_id,
            account_id=self.config.account_id,
            account_mode=self.config.account_mode,
            asof_ms=decision_ms,
            initial_capital_usdt=float(self.config.initial_capital_usdt),
            confirmed_cash_usdt=confirmed_cash,
            usable_cash_usdt=usable_cash,
            pending_funding_debits_usdt=0.0,
            unreleased_funding_credits_usdt=0.0,
            positions=pos_snaps,
            pending_targets=tuple(it for _, it in self.pending_intents),
            margin_snapshot=m_snap,
        )
        return asof_view, state

    def position_funding_cutoff_ms(self, sym: str, pos: _MutablePosition) -> int | None:
        """Return effective funding accrual cutoff respecting settlement terms or unpriceable quarantine."""
        if pos.quarantined_unpriceable and pos.quarantine_ms is not None:
            return int(pos.quarantine_ms)
        static = self._static_funding_cutoff.get(sym, _DYNAMIC_CUTOFF)
        if static is not _DYNAMIC_CUTOFF:
            return static
        spell_start = int(pos.spell_start_ms or 0)
        spec = self.v_reg.next_settlement_for(sym, spell_start, instrument_id=pos.instrument_id)
        if spec is not None:
            if not spec.source_hash and "unknown_settlement_source_hash" not in pos.funding_spell_violations:
                pos.funding_spell_violations.add("unknown_settlement_source_hash")
                self.record_violation(
                    int(spec.settlement_ms),
                    sym,
                    "UNKNOWN_SETTLEMENT_TERMS",
                    f"VenueSettlementSpec {spec.provenance_id!r} missing source_hash",
                )
            cutoff, err = self.v_reg.funding_cutoff_for_settlement(spec)
            if err is not None:
                if err not in pos.funding_spell_violations:
                    pos.funding_spell_violations.add(err)
                    self.record_violation(int(spec.settlement_ms), sym, "UNKNOWN_SETTLEMENT_TERMS", err)
                return int(spec.settlement_ms)
            return cutoff
        # Without documented venue settlement, funding NEVER accrues past hard ceiling or delisting!
        cands: list[int] = []
        ceil = self._ceilings.get(sym)
        if ceil is not None:
            cands.append(int(ceil))
        term_ms = self.v_reg.terminal_non_tradable_ms(sym, spell_start, instrument_id=pos.instrument_id)
        if term_ms is not None:
            cands.append(int(term_ms))
        return min(cands) if cands else None

    def _validate_spell_at(self, sym: str, pos: _MutablePosition, eff_end: int) -> None:
        spell_start = pos.spell_start_ms
        if spell_start is None or eff_end <= spell_start:
            return
        ok_cov, cov_reasons = self.funding_checks[sym].validate_exposure_interval(
            int(spell_start), eff_end
        )
        if not ok_cov:
            for r in cov_reasons:
                if r not in pos.funding_spell_violations:
                    pos.funding_spell_violations.add(r)
                    self.record_violation(eff_end, sym, "FUNDING_INTEGRITY_ERROR", r)

    def validate_full_funding_spell(self, sym: str, pos: _MutablePosition, horizon_ms: int) -> None:
        """Validate completeness, cadence, duplicates, and marks across the ENTIRE held exposure spell."""
        if pos.spell_start_ms is None:
            return
        if sym not in self.valid_funding_by_sym:
            return
        cutoff = self.position_funding_cutoff_ms(sym, pos)
        eff_end = min(int(horizon_ms), cutoff) if cutoff is not None else int(horizon_ms)
        self._validate_spell_at(sym, pos, eff_end)

    def _settle_events_in_window(
        self, sym: str, pos: _MutablePosition, led: FundingLedgerV2, win_start_ms: int, eff_end: int
    ) -> tuple[float, float]:
        if type(led) is FundingLedgerV2:
            lo, hi = self.funding_checks[sym].settlement_indices(win_start_ms, eff_end)
            if lo >= hi:
                return 0.0, 0.0
            return self._settle_funding_slice(sym, pos, led, lo, hi)

        settled_ids = self.settled_funding_ids[sym]
        events = led.settlements_in(
            win_start_ms,
            eff_end,
            boundary_shift_ms=self.config.funding_boundary_shift_ms,
            exclude_event_ids=settled_ids,
        )
        if not events:
            return 0.0, 0.0
        tot_cf = 0.0
        debits_only = 0.0
        adv_mult = self.config.adverse_funding_mult
        feat_verified = led.audit.feature_release_verified
        run_id = self.config.run_id
        account_id = self.config.account_id
        for ev in events:
            ev_id = str(ev["event_id"])
            if not bool(ev["mark_valid"]):
                self.record_violation(
                    int(ev["funding_time_ms"]),
                    sym,
                    "INVALID_FUNDING_MARK",
                    f"Stale or missing mark for event {ev_id} (age_ms={ev.get('mark_age_ms')})",
                )
                settled_ids.add(ev_id)
                continue
            cf = led.cashflow_for_event(
                ev,
                signed_pre_fill_units=pos.qty,
                multiplier=pos.multiplier,
                adverse_funding_mult=adv_mult,
            )
            settled_ids.add(ev_id)
            self.cash_usdt += cf
            self.cum_funding += cf
            pos.ep_funding += cf
            self.event_cash_deltas.append(cf)
            tot_cf += cf
            if cf < 0.0:
                debits_only += cf
            feat_rel_raw = ev.get("feature_release_ms")
            pol_rel_ms = (
                int(feat_rel_raw)
                if (feat_verified and feat_rel_raw is not None and not math.isnan(feat_rel_raw))
                else None
            )
            self.funding_cash_journal.append((pol_rel_ms, float(cf)))
            self.funding_rows.append(
                {
                    "run_id": run_id,
                    "account_id": account_id,
                    "event_id": self.next_event_id("fund"),
                    "funding_event_id": ev_id,
                    "symbol": sym,
                    "funding_time_ms": int(ev["funding_time_ms"]),
                    "pre_fill_units": float(pos.qty),
                    "multiplier": float(pos.multiplier),
                    "mark_price": float(ev["mark_price"]),
                    "mark_end_ms": int(ev["mark_end_ms"]),
                    "mark_available_ms": int(ev["mark_available_ms"]),
                    "mark_age_ms": int(ev["mark_age_ms"]),
                    "mark_source": str(ev["mark_source"]),
                    "mark_status": str(ev["mark_status"]),
                    "funding_rate": float(ev["funding_rate"]),
                    "cashflow_usdt": float(cf),
                    "cash_after_usdt": float(self.cash_usdt),
                }
            )
        return float(tot_cf), float(debits_only)

    def settle_funding_step(
        self, sym: str, pos: _MutablePosition, win_start_ms: int, win_end_ms: int
    ) -> float:
        """Combined single-cutoff funding settlement + last_funding_ms update for replay Phases 1 & 5."""
        if pos.quarantined_unpriceable and pos.quarantine_ms is not None:
            cutoff: int | None = int(pos.quarantine_ms)
        else:
            static = self._static_funding_cutoff.get(sym, _DYNAMIC_CUTOFF)
            cutoff = (
                static
                if static is not _DYNAMIC_CUTOFF
                else self.position_funding_cutoff_ms(sym, pos)
            )
        eff_end = min(win_end_ms, cutoff) if cutoff is not None else win_end_ms
        if win_end_ms <= win_start_ms:
            pos.last_funding_ms = eff_end
            return 0.0
        led = self.valid_funding_by_sym.get(sym)
        if led is None:
            if sym not in self.funding_by_symbol:
                self.record_violation(
                    win_end_ms, sym, "MISSING_FUNDING_LEDGER", "Held exposure without FundingLedgerV2"
                )
            pos.last_funding_ms = eff_end
            return 0.0
        spell_start = pos.spell_start_ms
        if spell_start is not None and eff_end > spell_start:
            f_idx = self.funding_checks[sym]
            if not (
                type(led) is FundingLedgerV2
                and f_idx._all_valid
                and led.coverage_spec is f_idx._cov_ref
                and f_idx._cov_start <= spell_start
                and eff_end <= f_idx._cov_end
                and spell_start < DEV_CUTOFF_MS
                and eff_end < DEV_CUTOFF_MS
            ):
                self._validate_spell_at(sym, pos, eff_end)
        if eff_end <= win_start_ms:
            pos.last_funding_ms = eff_end
            return 0.0
        if type(led) is FundingLedgerV2:
            f_idx = self.funding_checks[sym]
            lo, hi = f_idx.settlement_indices(win_start_ms, eff_end)
            if lo >= hi:
                pos.last_funding_ms = eff_end
                return 0.0
            # Rewind cursor? No, pass lo/hi directly via helper!
            _, debits_only = self._settle_funding_slice(sym, pos, led, lo, hi)
            pos.last_funding_ms = eff_end
            return debits_only
        _, debits_only = self._settle_events_in_window(sym, pos, led, win_start_ms, eff_end)
        pos.last_funding_ms = eff_end
        return debits_only

    def _settle_funding_slice(
        self, sym: str, pos: _MutablePosition, led: FundingLedgerV2, lo: int, hi: int
    ) -> tuple[float, float]:
        settled_ids = self.settled_funding_ids[sym]
        event_ids = led.event_ids
        mark_valid_mv = led._mark_valid_mv
        marks_mv = led._marks_mv
        rates_mv = led._rates_mv
        times_list = led._times_list
        mark_end_mv = led._mark_end_mv
        mark_avail_mv = led._mark_avail_mv
        mark_age_mv = led._mark_age_mv
        feat_rel_mv = led._feat_rel_mv
        mark_src_col = led._mark_source_col
        mark_st_col = led._mark_status_col
        tot_cf = 0.0
        debits_only = 0.0
        adv_mult = self.config.adverse_funding_mult
        feat_verified = led.audit.feature_release_verified
        run_id = self.config.run_id
        account_id = self.config.account_id
        qty_f = float(pos.qty)
        mult_f = float(pos.multiplier)
        neg_qm = -qty_f * mult_f
        funding_rows = self.funding_rows
        event_cash_deltas = self.event_cash_deltas
        funding_journal = self.funding_cash_journal
        for idx in range(lo, hi):
            ev_id = event_ids[idx]
            if ev_id in settled_ids:
                continue
            if not mark_valid_mv[idx]:
                age_v = mark_age_mv[idx]
                self.record_violation(
                    times_list[idx],
                    sym,
                    "INVALID_FUNDING_MARK",
                    f"Stale or missing mark for event {ev_id} (age_ms={age_v})",
                )
                settled_ids.add(ev_id)
                continue
            mark_px = marks_mv[idx]
            rate = rates_mv[idx]
            if not (math.isfinite(mark_px) and mark_px > 0.0 and math.isfinite(rate)):
                raise ValueError(
                    f"Non-finite mark ({mark_px}) or rate ({rate}) in funding event"
                )
            cf = neg_qm * mark_px * rate
            if adv_mult != 1.0 and cf < 0.0:
                cf *= float(adv_mult)
            settled_ids.add(ev_id)
            self.cash_usdt += cf
            self.cum_funding += cf
            pos.ep_funding += cf
            event_cash_deltas.append(cf)
            tot_cf += cf
            if cf < 0.0:
                debits_only += cf
            if feat_verified:
                fr_v = feat_rel_mv[idx]
                pol_rel_ms = int(fr_v) if not math.isnan(fr_v) else None
            else:
                pol_rel_ms = None
            funding_journal.append((pol_rel_ms, cf))
            self.event_seq += 1
            funding_rows.append(
                {
                    "run_id": run_id,
                    "account_id": account_id,
                    "event_id": f"{run_id}:{account_id}:fund:{self.event_seq}",
                    "funding_event_id": ev_id,
                    "symbol": sym,
                    "funding_time_ms": times_list[idx],
                    "pre_fill_units": qty_f,
                    "multiplier": mult_f,
                    "mark_price": mark_px,
                    "mark_end_ms": int(mark_end_mv[idx]),
                    "mark_available_ms": int(mark_avail_mv[idx]),
                    "mark_age_ms": int(mark_age_mv[idx]),
                    "mark_source": mark_src_col[idx],
                    "mark_status": mark_st_col[idx],
                    "funding_rate": rate,
                    "cashflow_usdt": cf,
                    "cash_after_usdt": float(self.cash_usdt),
                }
            )
        return float(tot_cf), float(debits_only)

    def settle_funding_window(self, sym: str, win_start_ms: int, win_end_ms: int) -> tuple[float, float]:
        """Settle raw funding events in (win_start_ms, eff_end]. Returns (total_cf, debits_only)."""
        pos = self.positions[sym]
        if abs(pos.qty) <= 1e-12 or win_end_ms <= win_start_ms:
            return 0.0, 0.0
        led = self.valid_funding_by_sym.get(sym)
        if led is None:
            if sym not in self.funding_by_symbol:
                self.record_violation(
                    win_end_ms, sym, "MISSING_FUNDING_LEDGER", "Held exposure without FundingLedgerV2"
                )
            return 0.0, 0.0

        cutoff = self.position_funding_cutoff_ms(sym, pos)
        eff_end = min(int(win_end_ms), cutoff) if cutoff is not None else int(win_end_ms)
        self._validate_spell_at(sym, pos, eff_end)
        if eff_end <= win_start_ms:
            return 0.0, 0.0
        return self._settle_events_in_window(sym, pos, led, win_start_ms, eff_end)

    def apply_venue_settlement(
        self, sym: str, pos: _MutablePosition, spec: VenueSettlementSpec
    ) -> None:
        """Apply documented non-fill venue settlement once chronologically with publication-gated cash."""
        s_key = _settlement_key(sym, spec)
        if s_key in self.consumed_settlements:
            self.record_violation(
                int(spec.settlement_ms),
                sym,
                "DUPLICATE_VENUE_SETTLEMENT",
                f"Documented settlement {spec.provenance_id!r} at {spec.settlement_ms} already consumed",
            )
            return
        if pos.spell_start_ms is not None and int(spec.settlement_ms) < int(pos.spell_start_ms):
            self.record_violation(
                int(pos.spell_start_ms),
                sym,
                "BACKDATED_VENUE_SETTLEMENT",
                f"Cannot apply settlement at {spec.settlement_ms} to exposure opened at {pos.spell_start_ms}",
            )
            return
        if not spec.source_hash:
            self.record_violation(
                int(spec.settlement_ms),
                sym,
                "UNKNOWN_SETTLEMENT_TERMS",
                f"VenueSettlementSpec {spec.provenance_id!r} missing source_hash",
            )
        cutoff, err = self.v_reg.funding_cutoff_for_settlement(spec)
        if err is not None:
            self.record_violation(int(spec.settlement_ms), sym, "UNKNOWN_SETTLEMENT_TERMS", err)
            eff_cutoff = int(spec.settlement_ms)
        else:
            eff_cutoff = int(cutoff) if cutoff is not None else int(spec.settlement_ms)
        if eff_cutoff > pos.last_funding_ms:
            self.settle_funding_window(sym, pos.last_funding_ms, eff_cutoff)
            pos.last_funding_ms = eff_cutoff
        else:
            self.validate_full_funding_spell(sym, pos, eff_cutoff)

        self.consumed_settlements.add(s_key)
        realized_s = pos.qty * pos.multiplier * (spec.settlement_price - pos.avg_entry_price)
        settled_delta = -pos.qty
        self.fill_signed_deltas[sym] += settled_delta
        self.cash_usdt += realized_s
        self.cum_settlement_pnl += realized_s
        pos.ep_settlement_pnl += realized_s
        self.event_cash_deltas.append(realized_s)
        self.settlement_cash_journal.append((int(spec.published_ms), float(realized_s)))
        self.settlement_rows.append(
            {
                "run_id": self.config.run_id,
                "account_id": self.config.account_id,
                "event_id": self.next_event_id("settle"),
                "symbol": sym,
                "instrument_id": pos.instrument_id,
                "settlement_ms": int(spec.settlement_ms),
                "published_ms": int(spec.published_ms),
                "settled_units": float(pos.qty),
                "settlement_price": float(spec.settlement_price),
                "realized_pnl_usdt": float(realized_s),
                "funding_treatment": spec.funding_treatment,
                "provenance_id": spec.provenance_id,
                "source_hash": spec.source_hash,
            }
        )
        pos.qty = 0.0
        pos.avg_entry_price = 0.0
        self.close_episode(pos, int(spec.settlement_ms), f"venue_settlement:{spec.provenance_id}")

    def close_episode(self, pos: _MutablePosition, close_ms: int, close_reason: str) -> None:
        if pos.episode_id is None:
            return
        net_ep = (
            pos.ep_realized_px_pnl + pos.ep_settlement_pnl + pos.ep_funding - pos.ep_fees
        )
        self.episode_rows.append(
            {
                "run_id": self.config.run_id,
                "account_id": self.config.account_id,
                "episode_id": pos.episode_id,
                "cohort_id": pos.cohort_id,
                "symbol": pos.symbol,
                "sleeve": pos.sleeve,
                "side": int(pos.ep_side),
                "entry_ms": int(pos.ep_entry_ms or close_ms),
                "exit_ms": int(close_ms),
                "hold_h": float((close_ms - (pos.ep_entry_ms or close_ms)) / HOUR_MS),
                "max_abs_units": float(pos.ep_max_abs_qty),
                "realized_price_pnl_usdt": float(pos.ep_realized_px_pnl),
                "settlement_pnl_usdt": float(pos.ep_settlement_pnl),
                "funding_usdt": float(pos.ep_funding),
                "fees_usdt": float(pos.ep_fees),
                "turnover_usdt": float(pos.ep_turnover),
                "net_pnl_usdt": float(net_ep),
                "initial_risk_usdt": pos.ep_initial_risk,
                "net_R": (
                    float(net_ep / pos.ep_initial_risk)
                    if pos.ep_initial_risk is not None and pos.ep_initial_risk > 0.0
                    else np.nan
                ),
                "close_reason": close_reason,
                "role_transitions": json.dumps(pos.role_history),
            }
        )
        pos.episode_id = None
        pos.spell_start_ms = None
        pos.last_fill_price = 0.0
        pos.last_accounting_mark = 0.0
        pos.quarantined_unpriceable = False
        pos.quarantine_ms = None
        pos.funding_spell_violations = set()
        pos.role = "flat"
        pos.role_history = []
        pos.cohort_id = None
        pos.ep_realized_px_pnl = 0.0
        pos.ep_settlement_pnl = 0.0
        pos.ep_funding = 0.0
        pos.ep_fees = 0.0
        pos.ep_turnover = 0.0
        pos.ep_initial_risk = None
        pos.ep_entry_ms = None
        pos.ep_side = 0
        pos.ep_max_abs_qty = 0.0

    def start_episode(
        self,
        pos: _MutablePosition,
        *,
        open_ms: int,
        side: int,
        abs_qty: float,
        role: str,
        sleeve: str,
        cohort_id: str | None,
        initial_risk_usdt: float | None,
    ) -> None:
        self.episode_seq += 1
        pos.episode_id = f"{self.config.account_id}:EP:{self.episode_seq}"
        if cohort_id is None:
            self.cohort_seq += 1
            pos.cohort_id = f"C:{pos.symbol}:{self.cohort_seq}"
        else:
            pos.cohort_id = cohort_id
        pos.spell_start_ms = int(open_ms)
        pos.quarantined_unpriceable = False
        pos.quarantine_ms = None
        pos.funding_spell_violations = set()
        pos.role = role
        pos.role_history = [(int(open_ms), role)]
        pos.sleeve = sleeve
        pos.ep_realized_px_pnl = 0.0
        pos.ep_settlement_pnl = 0.0
        pos.ep_funding = 0.0
        pos.ep_fees = 0.0
        pos.ep_turnover = 0.0
        pos.ep_initial_risk = initial_risk_usdt
        pos.ep_entry_ms = int(open_ms)
        pos.ep_side = int(side)
        pos.ep_max_abs_qty = float(abs_qty)

    def finalize_and_reconcile(self) -> V2ReplayResult:
        """Settle terminal boundary events, verify flat check, reconcile <= 1e-8 USDT, and build result."""
        config = self.config
        symbols = self.symbols
        positions = self.positions

        # Settle any exact boundary funding event or venue settlement at t_last_end (< W).
        if self.slot_grid:
            t_last_end = self.slot_grid[-1] + FIVE_MIN_MS
            if t_last_end < DEV_CUTOFF_MS:
                for sym in symbols:
                    pos = positions[sym]
                    if abs(pos.qty) > 1e-12:
                        if t_last_end > pos.last_funding_ms:
                            self.settle_funding_window(sym, pos.last_funding_ms, t_last_end)
                            cutoff_end = self.position_funding_cutoff_ms(sym, pos)
                            pos.last_funding_ms = (
                                min(t_last_end, cutoff_end) if cutoff_end is not None else t_last_end
                            )
                        else:
                            self.validate_full_funding_spell(sym, pos, t_last_end)
                        spec_end = self.v_reg.next_settlement_for(
                            sym, int(pos.spell_start_ms or 0), instrument_id=pos.instrument_id
                        )
                        if (
                            spec_end is not None
                            and int(spec_end.settlement_ms) <= t_last_end
                            and _settlement_key(sym, spec_end) not in self.consumed_settlements
                        ):
                            self.apply_venue_settlement(sym, pos, spec_end)

        # End-of-replay terminal check (NEVER fabricate end_of_data mark-as-fill!).
        open_end_rows: list[dict[str, Any]] = []
        open_unrealized_total = 0.0
        for sym in symbols:
            pos = positions[sym]
            if abs(pos.qty) > 1e-12:
                mk = pos.last_accounting_mark or pos.avg_entry_price
                unr = pos.qty * pos.multiplier * (mk - pos.avg_entry_price)
                open_unrealized_total += unr
                open_end_rows.append(
                    {
                        "symbol": sym,
                        "instrument_id": pos.instrument_id,
                        "signed_units": float(pos.qty),
                        "avg_entry_price": float(pos.avg_entry_price),
                        "last_mark_price": float(mk),
                        "unrealized_pnl_usdt": float(unr),
                        "spell_start_ms": pos.spell_start_ms,
                        "role": pos.role,
                        "cohort_id": pos.cohort_id,
                    }
                )

        if open_end_rows:
            terminal_status = "OPEN_UNCLOSED_AT_END"
            if config.require_terminal_flat:
                self.record_violation(
                    self.slot_grid[-1] + FIVE_MIN_MS if self.slot_grid else self.end_cap,
                    ",".join(r["symbol"] for r in open_end_rows),
                    "TERMINAL_OPEN_POSITION",
                    "Open inventory remained at authorized_end_ms (no end-of-data mark-as-fill allowed)",
                )
        else:
            terminal_status = "FLAT_CLEAN"

        final_equity = float(self.cash_usdt + open_unrealized_total)
        # Reconcile hourly MTM final row if post-final-slot boundary funding occurred.
        if self.hourly_mtm_rows and abs(self.hourly_mtm_rows[-1]["equity_usdt"] - final_equity) > 1e-12:
            diff_eq = final_equity - self.hourly_mtm_rows[-1]["equity_usdt"]
            self.hourly_mtm_rows[-1]["equity_usdt"] = final_equity
            self.hourly_mtm_rows[-1]["cash_usdt"] = float(self.cash_usdt)
            self.hourly_mtm_rows[-1]["bar_pnl_usdt"] += diff_eq
            self.hourly_mtm_rows[-1]["bar_pct"] = float(
                self.hourly_mtm_rows[-1]["bar_pnl_usdt"] / config.initial_capital_usdt
            )

        # Exact ledger reconciliation to <= 1e-8 USDT across events, episodes, hourly MTM, inventory.
        total_price_pnl_incl_settle = float(
            self.cum_realized_px_pnl + self.cum_settlement_pnl + open_unrealized_total
        )
        expected_final_eq = float(
            config.initial_capital_usdt + total_price_pnl_incl_settle + self.cum_funding - self.cum_fees
        )
        equity_err = abs(final_equity - expected_final_eq)
        cash_err = abs((self.cash_usdt - config.initial_capital_usdt) - sum(self.event_cash_deltas))
        mtm_sum = float(sum(r["bar_pnl_usdt"] for r in self.hourly_mtm_rows))
        mtm_err = (
            abs(mtm_sum - (final_equity - config.initial_capital_usdt))
            if self.hourly_mtm_rows
            else abs(final_equity - config.initial_capital_usdt)
        )
        closed_ep_net = float(sum(r["net_pnl_usdt"] for r in self.episode_rows))
        open_ep_net = float(
            sum(
                positions[s].ep_realized_px_pnl
                + positions[s].ep_settlement_pnl
                + positions[s].ep_funding
                - positions[s].ep_fees
                for s in symbols
                if positions[s].episode_id is not None
            )
            + open_unrealized_total
        )
        episode_err = abs((closed_ep_net + open_ep_net) - (final_equity - config.initial_capital_usdt))
        sleeve_net_by_name: dict[str, float] = {}
        for erow in self.episode_rows:
            sl = str(erow["sleeve"])
            sleeve_net_by_name[sl] = sleeve_net_by_name.get(sl, 0.0) + float(erow["net_pnl_usdt"])
        for s in symbols:
            p_s = positions[s]
            if p_s.episode_id is not None:
                mk_s = p_s.last_accounting_mark or p_s.avg_entry_price
                unr_s = p_s.qty * p_s.multiplier * (mk_s - p_s.avg_entry_price)
                sl = str(p_s.sleeve)
                sleeve_net_by_name[sl] = sleeve_net_by_name.get(sl, 0.0) + float(
                    p_s.ep_realized_px_pnl
                    + p_s.ep_settlement_pnl
                    + p_s.ep_funding
                    - p_s.ep_fees
                    + unr_s
                )
        sleeve_err = abs(sum(sleeve_net_by_name.values()) - (final_equity - config.initial_capital_usdt))
        inv_err = max(
            (abs(self.fill_signed_deltas[s] - positions[s].qty) for s in symbols),
            default=0.0,
        )
        max_reconcile_err = max(equity_err, cash_err, mtm_err, episode_err, sleeve_err, inv_err)
        reconciled_ok = max_reconcile_err <= V2_LEDGER_TOLERANCE_USDT
        if not reconciled_ok:
            self.record_violation(
                self.end_cap,
                "*",
                "LEDGER_RECONCILIATION_ERROR",
                f"max_err={max_reconcile_err:.3e} > tol={V2_LEDGER_TOLERANCE_USDT:.1e}",
            )

        be_bp_side: float | None = (
            float(10_000.0 * (total_price_pnl_incl_settle + self.cum_funding) / self.cum_turnover)
            if self.cum_turnover > 0.0
            else None
        )

        safety_verif_status = (
            "SAFETY_UNVERIFIED"
            if self.safety_unverified
            else ("BREACHED" if self.liquidation_or_safety_breached else "VERIFIED_BOUND")
        )

        if self.unpriceable_invalid:
            verdict: Literal[
                "PASS", "INVALID", "UNPRICEABLE_INVALID", "SAFETY_UNVERIFIED", "UNVERIFIED_EXECUTION"
            ] = "UNPRICEABLE_INVALID"
        elif self.exec_verif_status == "UNVERIFIED_EXECUTION":
            verdict = "UNVERIFIED_EXECUTION"
        elif not self.replay_valid or self.liquidation_or_safety_breached:
            verdict = "INVALID"
        elif self.safety_unverified:
            verdict = "SAFETY_UNVERIFIED"
        else:
            verdict = "PASS"

        net_pnl_usdt = float(final_equity - config.initial_capital_usdt)
        summary = {
            "engine_version": V2_ENGINE_VERSION,
            "account_mode": config.account_mode,
            "initial_capital_usdt": float(config.initial_capital_usdt),
            "final_cash_usdt": float(self.cash_usdt),
            "final_equity_usdt": float(final_equity),
            "net_pnl_usdt": net_pnl_usdt,
            "net_pct": float(net_pnl_usdt / config.initial_capital_usdt),
            "realized_price_pnl_usdt": float(self.cum_realized_px_pnl),
            "settlement_pnl_usdt": float(self.cum_settlement_pnl),
            "unrealized_price_pnl_usdt": float(open_unrealized_total),
            "total_price_pnl_usdt": total_price_pnl_incl_settle,
            "funding_usdt": float(self.cum_funding),
            "fees_usdt": float(self.cum_fees),
            "turnover_usdt": float(self.cum_turnover),
            "account_be_bp_side": be_bp_side,
            "n_intents": len(self.intent_rows),
            "n_fills": len(self.fill_rows),
            "n_rejections": len(self.rejection_rows),
            "n_funding_events": len(self.funding_rows),
            "n_settlements": len(self.settlement_rows),
            "n_violations": len(self.violations),
            "min_adverse_equity_usdt": float(self.min_adverse_equity),
            "min_maint_headroom_usdt": float(self.min_maint_headroom),
            "peak_init_margin_usdt": float(self.peak_init_margin),
            "peak_leverage": float(self.peak_leverage),
            "max_adverse_dd_usdt": float(self.max_adverse_dd_usdt),
            "max_adverse_dd_pct": float(self.max_adverse_dd_usdt / config.initial_capital_usdt),
            "liquidation_or_safety_breached": bool(self.liquidation_or_safety_breached),
            "terminal_status": terminal_status,
            "by_sleeve_net_pnl_usdt": dict(sorted(sleeve_net_by_name.items())),
        }
        reconciliation = {
            "tolerance_usdt": V2_LEDGER_TOLERANCE_USDT,
            "reconciled": bool(reconciled_ok),
            "equity_err_usdt": float(equity_err),
            "cash_err_usdt": float(cash_err),
            "hourly_mtm_err_usdt": float(mtm_err),
            "episode_err_usdt": float(episode_err),
            "sleeve_err_usdt": float(sleeve_err),
            "inventory_err_units": float(inv_err),
            "max_err_usdt": float(max_reconcile_err),
        }

        return V2ReplayResult(
            engine_version=V2_ENGINE_VERSION,
            run_id=config.run_id,
            account_id=config.account_id,
            account_mode=config.account_mode,
            verdict=verdict,
            replay_valid=bool(self.replay_valid),
            certification_valid=bool(
                self.certification_valid and self.replay_valid and not self.safety_unverified
            ),
            execution_verification_status=self.exec_verif_status,
            safety_verification_status=safety_verif_status,
            terminal_status=terminal_status,
            config_digest=config.config_digest(),
            data_digest=config.data_digest,
            rules_digest=self.r_sched.schedule_digest(),
            venue_registry_digest=self.v_reg.registry_digest(),
            intents=pd.DataFrame(self.intent_rows),
            attempts=pd.DataFrame(self.attempt_rows),
            rejections=pd.DataFrame(self.rejection_rows),
            fills=pd.DataFrame(self.fill_rows),
            funding_events=pd.DataFrame(self.funding_rows),
            settlements=pd.DataFrame(self.settlement_rows),
            episodes=pd.DataFrame(self.episode_rows),
            positions_end=pd.DataFrame(open_end_rows),
            risk_5m=self.risk_5m_rows.flush(),
            hourly_mtm=pd.DataFrame(self.hourly_mtm_rows),
            violations=pd.DataFrame(self.violations),
            frozen_intent_tape=tuple(self.tape_records),
            omitted_cohorts=frozenset(self.omitted_cohorts_local),
            summary=summary,
            reconciliation=reconciliation,
        )


__all__ = [
    "_V2ReplayContext",
    "_parse_strict_bool",
    "_settlement_key",
]
