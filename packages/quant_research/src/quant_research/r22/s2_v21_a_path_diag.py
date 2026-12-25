"""V21-A-PATH-DIAG: Dual-path (FROZEN vs HARD_ONLY) & ONE_STEP_CF counterfactual dataset (ML-2 ready).

Implements Astra Spec 1.1-1.5 on the 889 filled origins from 0bc03dc PORT_AGG_75 across
BASE_PROXY and ADVERSE_PROXY:
  1. ``origins.parquet``          (889 rows)
  2. ``entry_tickets.parquet``    (1,778 rows, lossless Decimal strings)
  3. ``path_5m.parquet``          (compact active-bar dual-path trace for FROZEN & HARD_ONLY)
  4. ``checkpoints.parquet``      (5,334 rows = 889 x 2 costs x {4H, 8H, 12H}, x1..x8 + ONE_STEP_CF)
  5. ``path_diagnostics.parquet`` (3,556 rows, strictly read-only diagnostic; banned from ML input)

All checkpoints use the original 4H signal clock ``t_h = t_0 + h`` (never reset from first fill).
All execution branches run natively on ``lifecycle.py`` with exact Decimal conservation,
PROTECTIVE_FIRST, LOW_THEN_HIGH, 10% prior-bar capacity, 1s activation, and 3s cancel latency.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from .._common import ZERO, D, ResearchError, exact
from ..records import LookaheadError
from . import lifecycle as life
from .market import project_data03_stream
from .s2_mech_contracts import DATA03_INVENTORY_SHA256, DATA03_MANIFEST_PATH
from .s2_v15_exec_contracts import (
    DEV_CUTOFF_MS,
    MS_1H,
    MS_4H,
    MS_5M,
    MS_DAY,
    OOS_START_MS,
    EpisodeResult,
    V15AssetPath,
)
from .s2_v15_exec_kernel import _EpisodeSettled
from .s2_v15_exec_tape import Tape5m, to_dec
from .s2_v15_short72_contracts import (
    ASSETS,
    COSTS,
    ExtendedExitPolicySpec,
    sha256_file,
)
from .s2_v15_short72_exec import _X3ProtEpisodeManager, assert_short72_episode_parity
from .s2_v20_port_engine import PortfolioResult, Trade

SOURCE_COMMIT_PORT_BASE = "0bc03dca7c968d25b37a7c4df716de5fe500771a"
CHECKPOINT_HOURS: tuple[int, ...] = (4, 8, 12)
PATH_KINDS: tuple[str, ...] = ("FROZEN", "HARD_ONLY")

INVALID_REASON_ENUM: tuple[str, ...] = (
    "NONE",
    "NOT_FILLED",
    "HARD_STOPPED",
    "FORCED_CLOSED",
    "PENDING_FLATTEN",
    "MISSING_MARK",
    "MISSING_REQUIRED_INPUT",
    "UNRESOLVED",
)
INVALID_REASON_SET: frozenset[str] = frozenset(INVALID_REASON_ENUM)

PathMode = Literal["FROZEN", "HARD_ONLY", "CF_EXIT_NOW", "CF_CONTINUE"]

# Causal flow lookback needs 7 completed 4H buckets = 28H prior to first checkpoint; 3 days suffices.
FLOW_START_MS: int = OOS_START_MS - 3 * MS_DAY


def make_origin_id(strategy_id: str, symbol: str, origin_ms: int, side: int) -> str:
    payload = f"{strategy_id}|{symbol}|{int(origin_ms)}|{int(side)}".encode()
    return hashlib.sha256(payload).hexdigest()


def strategy_id_for(exit_policy: str) -> str:
    return f"M1_COMP_BO_Q40:{exit_policy}"


def filter_version_for(path: V15AssetPath, origin_ms: int) -> str:
    eff = path.filters.resolve(origin_ms)
    return (
        f"{path.asset}:v1:"
        f"tick={eff.tick_size}:lot={eff.lot_step}:minq={eff.min_qty}:minn={eff.min_notional}"
    )


def tape_sha256_for(tape_source: str) -> str:
    p = Path(tape_source)
    if p.is_file():
        return sha256_file(p)
    return DATA03_INVENTORY_SHA256


@dataclass(frozen=True)
class Flow5m:
    """Read-only 5m perp & spot quote-volume / taker-buy arrays aligned to a 5m UTC grid."""

    asset: str
    first_open_ms: int
    perp_quote_volume: np.ndarray
    perp_taker_buy_quote_volume: np.ndarray
    spot_quote_volume: np.ndarray
    spot_taker_buy_quote_volume: np.ndarray
    perp_valid: np.ndarray
    spot_valid: np.ndarray

    def __post_init__(self) -> None:
        n = len(self.perp_quote_volume)
        if n < 2:
            raise ResearchError("Flow5m requires at least 2 bars")
        if self.first_open_ms + n * MS_5M >= DEV_CUTOFF_MS:
            raise LookaheadError("Flow5m reaches Holdout cutoff")

    @property
    def n_bars(self) -> int:
        return len(self.perp_quote_volume)

    def bar_index_for_open(self, open_ms: int) -> int:
        offset = open_ms - self.first_open_ms
        if offset < 0 or offset % MS_5M != 0:
            raise ResearchError(f"Flow5m timestamp {open_ms} misaligned")
        idx = offset // MS_5M
        if idx >= self.n_bars:
            raise ResearchError(f"Flow5m timestamp {open_ms} out of bounds")
        return int(idx)


def load_dev_flow_5m(
    asset: str,
    *,
    start_ms: int = FLOW_START_MS,
    end_ms: int = DEV_CUTOFF_MS,
    manifest_path: Path = DATA03_MANIFEST_PATH,
    expected_manifest_sha256: str = DATA03_INVENTORY_SHA256,
) -> Flow5m:
    """Load read-only DATA-03 5m perp and spot quote/taker-buy volumes strictly < Holdout."""
    if end_ms > DEV_CUTOFF_MS:
        raise LookaheadError("Flow5m end_ms exceeds Holdout cutoff")
    actual_sha = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    if actual_sha != expected_manifest_sha256:
        raise ResearchError("DATA-03 manifest SHA mismatch")

    times = np.arange(start_ms, end_ms - MS_5M, MS_5M, dtype=np.int64)
    arrays: dict[str, np.ndarray] = {}
    for mkt in ("perp", "spot"):
        df = project_data03_stream(
            manifest_path,
            symbol=asset,
            dataset="klines",
            market_type=mkt,
            frame="5m",
            columns=("quote_volume", "taker_buy_quote_volume"),
            start_ms=start_ms,
            end_ms=end_ms,
            expected_manifest_sha256=expected_manifest_sha256,
        ).data
        if (df["available_ms"] != df["event_time_ms"]).any() or (
            df["close_ms"] >= DEV_CUTOFF_MS
        ).any():
            raise LookaheadError(f"Non-causal or Holdout flow row in {asset} {mkt}")
        indexed = df.set_index("open_ms")[["quote_volume", "taker_buy_quote_volume"]].reindex(times)
        qv = indexed["quote_volume"].to_numpy(dtype=np.float64)
        tb = indexed["taker_buy_quote_volume"].to_numpy(dtype=np.float64)
        arrays[f"{mkt}_qv"] = qv
        arrays[f"{mkt}_tb"] = tb
        arrays[f"{mkt}_valid"] = np.isfinite(qv) & np.isfinite(tb) & (qv > 0.0)

    return Flow5m(
        asset=asset,
        first_open_ms=int(times[0]),
        perp_quote_volume=arrays["perp_qv"],
        perp_taker_buy_quote_volume=arrays["perp_tb"],
        spot_quote_volume=arrays["spot_qv"],
        spot_taker_buy_quote_volume=arrays["spot_tb"],
        perp_valid=arrays["perp_valid"],
        spot_valid=arrays["spot_valid"],
    )


def make_synthetic_flow(
    tape: Tape5m,
    *,
    perp_qvol: float = 1_000_000.0,
    perp_tb_ratio: float = 0.55,
    spot_qvol: float = 500_000.0,
    spot_tb_ratio: float = 0.60,
) -> Flow5m:
    """Build synthetic Flow5m aligned 1-to-1 with a Tape5m for unit and invariance tests."""
    n = tape.n_bars
    pqv = np.full(n, perp_qvol, dtype=np.float64)
    ptb = np.full(n, perp_qvol * perp_tb_ratio, dtype=np.float64)
    sqv = np.full(n, spot_qvol, dtype=np.float64)
    stb = np.full(n, spot_qvol * spot_tb_ratio, dtype=np.float64)
    return Flow5m(
        asset=tape.asset,
        first_open_ms=tape.first_open_ms,
        perp_quote_volume=pqv,
        perp_taker_buy_quote_volume=ptb,
        spot_quote_volume=sqv,
        spot_taker_buy_quote_volume=stb,
        perp_valid=np.ones(n, dtype=bool),
        spot_valid=np.ones(n, dtype=bool),
    )


@dataclass(frozen=True)
class BarSnapshot:
    """Per-5m-bar completed-close execution state for path_5m and causal feature evaluation."""

    open_ms: int
    close_ms: int
    bar_idx: int
    perp_close: float
    mark_close: float
    mark_valid: bool
    signed_open_qty: float
    entry_vwap_to_date: float
    cum_funding_usdt: float
    cum_fees_usdt: float
    cum_impact_usdt: float
    path_alive: bool
    stop_triggered: bool
    exit_triggered: bool
    exit_event: str


@dataclass(frozen=True)
class EntryExecutionStats:
    """Lossless Decimal entry fill accounting shared across FROZEN, HARD_ONLY, and ONE_STEP_CF."""

    entry_vwap: Decimal | None  # executed fill VWAP (includes entry impact)
    entry_reference_px: Decimal | None  # unslipped open reference VWAP
    entry_fee_usdt: Decimal
    entry_impact_usdt: Decimal
    first_fill_ms: int | None
    last_entry_fill_ms: int | None
    entry_complete: bool
    entry_mark_gap: bool


@dataclass(frozen=True)
class CheckpointPreState:
    """Exact state observed right at checkpoint_ms BEFORE discretionary decision at checkpoint_ms."""

    checkpoint_h: int
    checkpoint_ms: int
    alive: bool
    action: str  # "HOLD", "EXIT", "EXITED", "HARD_STOPPED", "FORCED_CLOSED", "NOT_FILLED", "PENDING_FLATTEN"
    signed_open_qty: Decimal
    entry_vwap_to_date: Decimal | None
    mark_valid: bool


@dataclass(frozen=True)
class NativePathRun:
    episode: EpisodeResult
    entry_stats: EntryExecutionStats
    bars: tuple[BarSnapshot, ...]
    cp_states: dict[int, CheckpointPreState]


@dataclass
class _V21PathManager(_X3ProtEpisodeManager):
    """Native lifecycle.py episode manager supporting FROZEN, HARD_ONLY, CF_EXIT_NOW, CF_CONTINUE."""

    mode: PathMode = "FROZEN"
    cf_checkpoint_ms: int | None = None
    record_checkpoints: bool = False

    entry_exec_notional_sum: Decimal = ZERO
    entry_fee_usdt: Decimal = ZERO
    entry_impact_usdt: Decimal = ZERO
    last_entry_fill_ms: int | None = None
    exit_event_this_bar: str = ""
    stop_triggered_seen: bool = False
    exit_triggered_seen: bool = False
    cp_states: dict[int, CheckpointPreState] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        super().__post_init__()
        self.cp_states = {}
        if self.mode in ("CF_EXIT_NOW", "CF_CONTINUE") and self.cf_checkpoint_ms is None:
            raise ResearchError(f"{self.mode} requires cf_checkpoint_ms")

    @property
    @exact
    def executed_entry_vwap(self) -> Decimal | None:
        if self.open_qty_sum <= ZERO:
            return None
        return self.entry_exec_notional_sum / self.open_qty_sum

    @exact
    def decide(
        self,
        now_ms: int,
        bar_close_price: Decimal,
        state: life.State,
        path: V15AssetPath,
    ) -> tuple[life.Intent | life.Cancel, ...]:
        if not self.entry_submitted:
            return super().decide(now_ms, bar_close_price, state, path)

        is_cp = (
            self.record_checkpoints
            and now_ms > self.origin_ms
            and (now_ms - self.origin_ms) in {h * MS_1H for h in CHECKPOINT_HOURS}
        )
        cp_h = (now_ms - self.origin_ms) // MS_1H if is_cp else 0
        was_flattening = self.flattening

        if self.mode == "FROZEN":
            actions = super().decide(now_ms, bar_close_price, state, path)
            if self.flattening and not was_flattening:
                self.exit_triggered_seen = True
            if is_cp:
                if state.quantity == ZERO:
                    act = (
                        "HARD_STOPPED"
                        if self.stopped and self.exit_reason == "PROTECTIVE"
                        else (
                            "FORCED_CLOSED"
                            if self.exit_reason == "FORCED"
                            else ("NOT_FILLED" if self.open_qty_sum == ZERO else "EXITED")
                        )
                    )
                    alive = False
                elif state.triggered:
                    act = "HARD_STOPPED"
                    alive = False
                elif was_flattening:
                    act = "PENDING_FLATTEN"
                    alive = False
                elif self.flattening and not was_flattening:
                    act = "EXIT"
                    alive = True
                else:
                    act = "HOLD"
                    alive = True
                self.cp_states[cp_h] = CheckpointPreState(
                    checkpoint_h=cp_h,
                    checkpoint_ms=now_ms,
                    alive=alive,
                    action=act,
                    signed_open_qty=state.quantity,
                    entry_vwap_to_date=self.executed_entry_vwap,
                    mark_valid=True,  # refined from tape outside
                )
            return actions

        # HARD_ONLY, CF_EXIT_NOW, CF_CONTINUE share exact entry/cancel/blocked_slots/cap handling.
        if (
            now_ms > self.origin_ms
            and (now_ms - self.origin_ms) % MS_4H == 0
            and (state.quantity != ZERO or bool(state.orders))
        ):
            self.blocked_slots += 1

        if state.quantity == ZERO and not state.orders:
            return ()

        actions_list: list[life.Intent | life.Cancel] = []
        cancelled_now: set[str] = set()
        entry_ord: life.Order | None = None
        for o in state.orders:
            if o.intent.stop is not None:
                entry_ord = o
                break

        if (
            entry_ord is not None
            and entry_ord.cancel_ms is None
            and now_ms >= self.first_eligible_bar_close_ms
        ):
            actions_list.append(life.Cancel(entry_ord.intent.key))
            cancelled_now.add(entry_ord.intent.key)
            self.cancel_requested_ms = now_ms

        def _flatten(reason: str) -> None:
            self.flattening = True
            self.exit_triggered_seen = True
            if not self.exit_reason:
                self.exit_reason = reason
            flat_prefix = f"{self.ep_id}:f"
            for o in state.orders:
                if (
                    not o.intent.key.startswith(flat_prefix)
                    and o.cancel_ms is None
                    and o.intent.key not in cancelled_now
                ):
                    actions_list.append(life.Cancel(o.intent.key))
                    cancelled_now.add(o.intent.key)
            if state.quantity != ZERO:
                pending_red = sum(
                    (o.remaining for o in state.orders if o.intent.stop is None), ZERO
                )
                uncovered = abs(state.quantity) - pending_red
                if uncovered > ZERO:
                    self.flatten_seq += 1
                    delta = -uncovered if state.quantity > ZERO else uncovered
                    actions_list.append(
                        life.Intent(f"{self.ep_id}:f{self.flatten_seq}", delta, stop=None)
                    )

        # Keep prior 4H close strictly synchronized across ALL modes for CF_CONTINUE continuity!
        prev_4h_close = self.x3_last_4h_close
        if now_ms > self.origin_ms and (now_ms - self.origin_ms) % MS_4H == 0:
            self.x3_last_4h_close = bar_close_price

        if is_cp and self.mode == "HARD_ONLY":
            if state.quantity == ZERO:
                act = (
                    "HARD_STOPPED"
                    if self.stopped and self.exit_reason == "PROTECTIVE"
                    else (
                        "FORCED_CLOSED"
                        if self.exit_reason == "FORCED"
                        else ("NOT_FILLED" if self.open_qty_sum == ZERO else "EXITED")
                    )
                )
                alive = False
            elif state.triggered:
                act = "HARD_STOPPED"
                alive = False
            elif self.flattening:
                act = "PENDING_FLATTEN"
                alive = False
            else:
                act = "HOLD"
                alive = True
            self.cp_states[cp_h] = CheckpointPreState(
                checkpoint_h=cp_h,
                checkpoint_ms=now_ms,
                alive=alive,
                action=act,
                signed_open_qty=state.quantity,
                entry_vwap_to_date=self.executed_entry_vwap,
                mark_valid=True,
            )

        if self.flattening:
            _flatten(self.exit_reason or "FLATTEN")
            return tuple(actions_list)

        if now_ms >= self.cap_ms:
            if state.quantity != ZERO:
                _flatten("TIME")
            return tuple(actions_list)

        if state.quantity == ZERO:
            return tuple(actions_list)

        if self.mode == "HARD_ONLY":
            return tuple(actions_list)

        assert self.cf_checkpoint_ms is not None
        if self.mode == "CF_EXIT_NOW":
            if now_ms == self.cf_checkpoint_ms:
                h_cf = (self.cf_checkpoint_ms - self.origin_ms) // MS_1H
                _flatten(f"CF_EXIT_{h_cf}H")
            return tuple(actions_list)

        # mode == "CF_CONTINUE": suppress discretionary exits for now_ms <= cf_checkpoint_ms;
        # from the next 4H checkpoint onward, run the exact frozen X3 / X3_PROT@72H logic.
        if now_ms <= self.cf_checkpoint_ms:
            return tuple(actions_list)

        s = Decimal(self.side)
        hit_x3 = False
        if now_ms in self.x3_checkpoint_set:
            hit_x3 = (
                s * (bar_close_price - self.signal_close) <= ZERO
                and s * (bar_close_price - prev_4h_close) <= ZERO
            )

        if self.exit_spec.kind == "X3":
            if hit_x3:
                age_h = (now_ms - self.origin_ms) // MS_1H
                _flatten(f"X3_INVAL_{age_h}H")
            return tuple(actions_list)

        # X3_PROT@72H
        if now_ms <= self.protect_after_ms:
            if hit_x3:
                age_h = (now_ms - self.origin_ms) // MS_1H
                _flatten(f"X3_INVAL_{age_h}H")
            elif now_ms == self.protect_after_ms:
                self.prot_best_close = bar_close_price
            return tuple(actions_list)

        if self.side == 1:
            self.prot_best_close = (
                bar_close_price
                if self.prot_best_close is None
                else max(self.prot_best_close, bar_close_price)
            )
        else:
            self.prot_best_close = (
                bar_close_price
                if self.prot_best_close is None
                else min(self.prot_best_close, bar_close_price)
            )
        trail_dist = self.exit_spec.trail_atr_mult * self.entry_atr
        floor_thresh = self.entry_vwap
        assert floor_thresh is not None
        if self.side == 1:
            hit_floor = bar_close_price <= floor_thresh
            hit_trail = bar_close_price <= self.prot_best_close - trail_dist
        else:
            hit_floor = bar_close_price >= floor_thresh
            hit_trail = bar_close_price >= self.prot_best_close + trail_dist
        if hit_floor or hit_trail or hit_x3:
            if hit_floor and hit_trail:
                reason = "X3P_FLOOR_TRAIL"
            elif hit_floor:
                reason = "X3P_FLOOR"
            elif hit_trail:
                reason = "X3P_TRAIL"
            else:
                age_h = (now_ms - self.origin_ms) // MS_1H
                reason = f"X3_INVAL_{age_h}H"
            _flatten(reason)
        return tuple(actions_list)

    @exact
    def book_step(
        self,
        step: life.Step,
        prev_state: life.State | None,
        prev_time_ms: int | None,
    ) -> None:
        super().book_step(step, prev_state, prev_time_ms)
        for p in step.postings:
            if p.delta:
                if p.phase == "OPEN":
                    abs_d = abs(p.delta)
                    self.entry_exec_notional_sum += abs_d * p.price
                    self.entry_fee_usdt += p.fee
                    self.entry_impact_usdt += p.delta * (p.price - p.reference)
                    self.last_entry_fill_ms = p.time_ms
                elif p.phase in ("PROTECTIVE", "FORCED"):
                    self.stop_triggered_seen = True
                    self.exit_event_this_bar = p.phase
                elif p.phase == "EXIT":
                    self.exit_triggered_seen = True
                    self.exit_event_this_bar = self.exit_reason or "EXIT"
        if step.state.triggered:
            self.stop_triggered_seen = True


@exact
def run_path_episode_native(
    tape: Tape5m,
    *,
    bar_idx: int,
    side: int,
    atr_4h: Decimal,
    exit_spec: ExtendedExitPolicySpec,
    path: V15AssetPath,
    cash: Decimal,
    stop_px: Decimal,
    planned_qty: Decimal,
    mode: PathMode,
    cf_checkpoint_ms: int | None = None,
    record_bars: bool = False,
    record_checkpoints: bool = False,
    max_bars_after_cap: int = 48,
) -> NativePathRun:
    """Execute one episode natively on ``lifecycle.replay`` for FROZEN, HARD_ONLY, or ONE_STEP_CF."""
    origin_ms = int(tape.time[bar_idx])
    budget = cash * path.config.risk_fraction
    sig_close = to_dec(tape.close[bar_idx - 1])
    sig_mark_ok = bool(tape.mark_valid[bar_idx - 1])

    cap_bars = exit_spec.cap_hours * 12
    last_k = min(tape.n_bars - 1, bar_idx + cap_bars + max_bars_after_cap)
    hit_tape_end = last_k == tape.n_bars - 1
    last_close_ms = int(tape.time[last_k]) + MS_5M

    f_lo = int(np.searchsorted(tape.ft, origin_ms, side="right"))
    f_hi = int(np.searchsorted(tape.ft, last_close_ms, side="right"))
    funding_times = tuple(int(x) for x in tape.ft[f_lo:f_hi])

    ep_id = f"{path.asset}:{origin_ms}:{side}:{exit_spec.label}:{mode}"
    mgr = _V21PathManager(
        asset=path.asset,
        origin_ms=origin_ms,
        side=side,
        exit_spec=exit_spec,  # type: ignore[arg-type]
        ep_id=ep_id,
        cash0=cash,
        budget=budget,
        entry_atr=atr_4h,
        signal_close=sig_close,
        planned_stop=stop_px,
        planned_qty=planned_qty,
        mode=mode,
        cf_checkpoint_ms=cf_checkpoint_ms,
        record_checkpoints=record_checkpoints,
    )

    terms = path.terms
    cap_frac = path.config.capacity_fraction
    probe_order = ("low", "high") if path.config.probes == "LOW_THEN_HIGH" else ("high", "low")
    quality = tape.quality
    prov = tape.source_tag

    rem_cap = ZERO
    current_bar_close_px = sig_close
    mark_gap_hit = not sig_mark_ok
    entry_mark_gap = not sig_mark_ok
    prev_state: life.State | None = None
    prev_time_ms: int | None = None
    settled_box: list[tuple[Decimal, int, bool]] = []
    bar_rows: list[BarSnapshot] = []
    active_k = bar_idx - 1

    def _rec(
        t_ms: int,
        src: str,
        obs: life.Observation,
        *,
        terminal: bool = False,
        allow_decision: bool = False,
    ) -> life.Record:
        return life.Record(
            instrument=path.asset,
            source=src,
            time_ms=t_ms,
            available_ms=t_ms,
            value=obs,
            provenance=prov,
            quality=quality,  # type: ignore[arg-type]
            terminal=terminal,
            allow_decision=allow_decision,
        )

    def _record_stream():
        nonlocal rem_cap, current_bar_close_px, mark_gap_hit, entry_mark_gap, active_k
        current_bar_close_px = sig_close
        m_init = tape.mark_price(bar_idx - 1, "close", allow_perp_proxy=True)
        assert m_init is not None
        yield _rec(
            origin_ms,
            f"dec@{bar_idx}",
            life.Observation(mark=m_init, allow_discretionary=False),
            allow_decision=True,
        )
        f_cursor = f_lo
        for k in range(bar_idx, last_k + 1):
            active_k = k
            mgr.exit_event_this_bar = ""
            open_k = int(tape.time[k])
            close_k = open_k + MS_5M
            is_last = k == last_k
            tradable = bool(tape.volume[k] > 0.0)
            if not tape.mark_valid[k]:
                mark_gap_hit = True
                if mgr.last_entry_fill_ms is None or open_k <= mgr.last_entry_fill_ms:
                    entry_mark_gap = True
            rem_cap = tape.bar_capacity(k, lot=terms.lot, capacity_fraction=cap_frac)

            m_open = tape.mark_price(k, "open", allow_perp_proxy=True)
            assert m_open is not None
            yield _rec(
                open_k,
                f"open@{k}",
                life.Observation(
                    mark=m_open,
                    trade=to_dec(tape.open[k]) if tradable else None,
                    capacity=rem_cap if tradable else ZERO,
                    allow_discretionary=tradable,
                ),
            )

            on_grid_rate: Decimal | None = None
            while f_cursor < f_hi and int(tape.ft[f_cursor]) <= close_k:
                ft_ms = int(tape.ft[f_cursor])
                f_rate_d = to_dec(tape.f_rate[f_cursor])
                f_cursor += 1
                if ft_ms == close_k:
                    on_grid_rate = f_rate_d
                    break
                m_prev = tape.mark_price(k - 1, "close", allow_perp_proxy=True)
                assert m_prev is not None
                if not tape.mark_valid[k - 1]:
                    mark_gap_hit = True
                yield _rec(
                    ft_ms,
                    f"fund@{ft_ms}",
                    life.Observation(
                        mark=m_prev,
                        rate=f_rate_d,
                        capacity=rem_cap if tradable else ZERO,
                        sequence="UNKNOWN" if tradable else None,
                        allow_discretionary=False,
                        protective_low=to_dec(tape.low[k]) if tradable else None,
                        protective_high=to_dec(tape.high[k]) if tradable else None,
                    ),
                )

            for field in probe_order:
                m_ext = tape.mark_price(k, field, allow_perp_proxy=True)
                assert m_ext is not None
                p_ext = to_dec(getattr(tape, field)[k]) if tradable else None
                yield _rec(
                    close_k,
                    f"{field}@{k}",
                    life.Observation(
                        mark=m_ext,
                        capacity=rem_cap if tradable else ZERO,
                        allow_discretionary=False,
                        protective_low=p_ext if field == "low" else None,
                        protective_high=p_ext if field == "high" else None,
                    ),
                )

            m_close = tape.mark_price(k, "close", allow_perp_proxy=True)
            assert m_close is not None
            current_bar_close_px = to_dec(tape.close[k])
            if is_last:
                yield _rec(
                    close_k,
                    f"term@{k}",
                    life.Observation(
                        mark=m_close,
                        trade=current_bar_close_px,
                        capacity=rem_cap if tradable else ZERO,
                        rate=on_grid_rate,
                        sequence=path.config.priority if on_grid_rate is not None else None,
                        allow_discretionary=False,
                    ),
                    terminal=True,
                    allow_decision=False,
                )
            else:
                yield _rec(
                    close_k,
                    f"close@{k}",
                    life.Observation(
                        mark=m_close,
                        rate=on_grid_rate,
                        allow_discretionary=False,
                    ),
                    terminal=False,
                    allow_decision=True,
                )

    def _emit_bar_snapshot(k_bar: int, st: life.State, alive: bool) -> None:
        if not record_bars or k_bar < bar_idx:
            return
        open_k = int(tape.time[k_bar])
        close_k = open_k + MS_5M
        mv = bool(tape.mark_valid[k_bar])
        mc = float(tape.m_close[k_bar]) if mv else float("nan")
        ev = mgr.executed_entry_vwap
        bar_rows.append(
            BarSnapshot(
                open_ms=open_k,
                close_ms=close_k,
                bar_idx=k_bar,
                perp_close=float(tape.close[k_bar]),
                mark_close=mc,
                mark_valid=mv,
                signed_open_qty=float(st.quantity),
                entry_vwap_to_date=float(ev) if ev is not None else float("nan"),
                cum_funding_usdt=float(mgr.funding_usdt),
                cum_fees_usdt=float(mgr.fees_usdt),
                cum_impact_usdt=float(mgr.impact_usdt),
                path_alive=alive,
                stop_triggered=bool(mgr.stop_triggered_seen or st.triggered),
                exit_triggered=bool(mgr.exit_triggered_seen),
                exit_event=mgr.exit_event_this_bar if not alive else "",
            )
        )

    def _policy(row: life.Record, state: life.State):
        return mgr.decide(row.available_ms, current_bar_close_px, state, path)

    def _on_step(step: life.Step) -> None:
        nonlocal rem_cap, prev_state, prev_time_ms
        for p in step.postings:
            if p.phase in ("OPEN", "EXIT", "PROTECTIVE", "FORCED") and p.delta:
                used = abs(p.delta)
                if used >= rem_cap > ZERO and (step.state.orders or step.state.triggered):
                    mgr.capacity_clipped = True
                rem_cap = max(ZERO, rem_cap - used)
        mgr.book_step(step, prev_state, prev_time_ms)
        prev_state = step.state
        prev_time_ms = step.record.time_ms

        settled_now = bool(
            step.state.insolvent
            or step.record.terminal
            or (mgr.entry_submitted and step.state.quantity == ZERO and not step.state.orders)
        )
        src = step.record.source
        if settled_now:
            # Record closing snapshot on settlement bar (for open@k settlement, the prior bar k-1
            # was already emitted at close@(k-1); emit terminal bar k with path_alive=False).
            if not bar_rows or bar_rows[-1].bar_idx != active_k:
                _emit_bar_snapshot(active_k, step.state, alive=False)
            if step.state.insolvent:
                settled_box.append((step.state.cash, step.record.time_ms, False))
                return
            if step.record.terminal:
                unresolved = any(p.phase == "TERMINAL" for p in step.postings) or any(
                    o.status == "EXPIRED" for o in step.finished
                )
                settled_box.append(
                    (step.state.cash, step.record.time_ms, unresolved or hit_tape_end)
                )
                return
            settled_box.append((step.state.cash, step.record.time_ms, False))
            raise _EpisodeSettled

        if src.startswith("close@"):
            _emit_bar_snapshot(active_k, step.state, alive=True)

    try:
        life.replay(
            _record_stream(),
            _policy,
            cash=cash,
            terms=terms,
            execution=path.execution,
            funding_times=funding_times,
            scenario=path.config.priority,
            on_step=_on_step,
        )
    except _EpisodeSettled:
        pass

    if not settled_box:
        raise ResearchError(f"Episode {ep_id} failed to settle")
    final_cash, res_ms, unresolved = settled_box[-1]
    ep = mgr.build_result(
        path=path,
        final_cash=final_cash,
        resolution_ms=res_ms,
        unresolved_tail=unresolved,
        mark_gap_exposed=mark_gap_hit,
        strict_mark_gap_unsupported=False,
    )

    # Populate any checkpoints not reached (because trade terminated before checkpoint_ms)
    cp_out: dict[int, CheckpointPreState] = {}
    if record_checkpoints:
        for h in CHECKPOINT_HOURS:
            t_h = origin_ms + h * MS_1H
            k_cp_bar = tape.bar_index_for_open(t_h - MS_5M)
            mv = bool(tape.mark_valid[k_cp_bar])
            if h in mgr.cp_states:
                st_cp = mgr.cp_states[h]
                cp_out[h] = CheckpointPreState(
                    checkpoint_h=h,
                    checkpoint_ms=t_h,
                    alive=st_cp.alive and mv,
                    action=st_cp.action if mv else "MISSING_MARK",
                    signed_open_qty=st_cp.signed_open_qty,
                    entry_vwap_to_date=st_cp.entry_vwap_to_date,
                    mark_valid=mv,
                )
            else:
                if ep.filled_qty <= ZERO:
                    act = "NOT_FILLED"
                elif ep.exit_reason == "FORCED":
                    act = "FORCED_CLOSED"
                elif ep.stopped or ep.exit_reason == "PROTECTIVE":
                    act = "HARD_STOPPED"
                else:
                    act = "EXITED"
                cp_out[h] = CheckpointPreState(
                    checkpoint_h=h,
                    checkpoint_ms=t_h,
                    alive=False,
                    action=act,
                    signed_open_qty=ZERO,
                    entry_vwap_to_date=mgr.executed_entry_vwap,
                    mark_valid=mv,
                )

    entry_stats = EntryExecutionStats(
        entry_vwap=mgr.executed_entry_vwap,
        entry_reference_px=ep.entry_vwap,
        entry_fee_usdt=mgr.entry_fee_usdt,
        entry_impact_usdt=mgr.entry_impact_usdt,
        first_fill_ms=ep.first_fill_ms,
        last_entry_fill_ms=mgr.last_entry_fill_ms,
        entry_complete=(ep.filled_qty == ep.planned_qty and ep.filled),
        entry_mark_gap=entry_mark_gap,
    )
    return NativePathRun(
        episode=ep, entry_stats=entry_stats, bars=tuple(bar_rows), cp_states=cp_out
    )


def compute_checkpoint_features(
    *,
    symbol: str,
    side: int,
    origin_ms: int,
    checkpoint_h: int,
    signal_close: float,
    ticket_unit: float,
    hard_bars_prefix: list[BarSnapshot],
    tapes: dict[str, Tape5m],
    flow: Flow5m,
) -> dict[str, Any]:
    """Compute exact 8 strictly causal features x1..x8 at checkpoint_ms = origin_ms + h*1H.

    Prefix-truncation & future-data mutation invariant:
      - Never reads any bar with ``close_ms > checkpoint_ms`` (only indices ``<= k_cp - 1``).
      - ``feature_max_available_ms`` is strictly ``checkpoint_ms``.
    """
    checkpoint_ms = origin_ms + checkpoint_h * MS_1H
    tape = tapes[symbol]
    k_origin = tape.bar_index_for_open(origin_ms)
    # Last completed 5m bar at checkpoint_ms has open_ms == checkpoint_ms - MS_5M
    k_last = tape.bar_index_for_open(checkpoint_ms - MS_5M)
    k_cp = k_last + 1  # exclusive end index

    # x1: age_fraction = h / 12
    x1 = float(checkpoint_h / 12.0)

    # x2, x3, x4 from completed 5m mark_close on HARD_ONLY prefix (close_ms <= checkpoint_ms)
    coverage_ok = True
    prefix_valid = [b for b in hard_bars_prefix if b.close_ms <= checkpoint_ms]
    open_bars = [b for b in prefix_valid if b.signed_open_qty != 0.0]

    x2 = float("nan")
    x3 = float("nan")
    x4 = float("nan")
    mark_at_cp_valid = bool(tape.mark_valid[k_last])
    if open_bars and mark_at_cp_valid and ticket_unit > 0.0:
        g_vals: list[float] = []
        for b in open_bars:
            if (
                not b.mark_valid
                or not np.isfinite(b.mark_close)
                or not np.isfinite(b.entry_vwap_to_date)
            ):
                coverage_ok = False
                continue
            q_e = abs(b.signed_open_qty)
            b_i = ticket_unit * q_e
            if b_i > 0.0:
                g_vals.append(side * q_e * (b.mark_close - b.entry_vwap_to_date) / b_i)
        last_open = open_bars[-1]
        if (
            last_open.close_ms == checkpoint_ms
            and last_open.mark_valid
            and np.isfinite(last_open.mark_close)
            and np.isfinite(last_open.entry_vwap_to_date)
        ):
            q_now = abs(last_open.signed_open_qty)
            b_now = ticket_unit * q_now
            x2 = float(side * q_now * (last_open.mark_close - last_open.entry_vwap_to_date) / b_now)
        if g_vals:
            x3 = float(max(0.0, max(g_vals)))
            x4 = float(min(0.0, min(g_vals)))
    else:
        if not mark_at_cp_valid:
            coverage_ok = False

    # x5: breakout_acceptance = fraction of completed 5m closes in (t_0, t_h] with s*(C_u - C_{t_0}) > 0
    closes_window = tape.close[k_origin:k_cp]
    if len(closes_window) != checkpoint_h * 12:
        raise ResearchError("Unexpected 5m bar count in breakout_acceptance window")
    x5 = float(np.mean((side * (closes_window - signal_close)) > 0.0))

    # x6: volume_continuation = log(last_4h_perp_qvol / mean(prior_6_completed_4h_qvol))
    f_last = flow.bar_index_for_open(checkpoint_ms - MS_5M)
    f_cp = f_last + 1
    x6 = float("nan")
    if f_cp >= 7 * 48:
        cur_qv = flow.perp_quote_volume[f_cp - 48 : f_cp]
        prev_qv = flow.perp_quote_volume[f_cp - 7 * 48 : f_cp - 48]
        if np.isfinite(cur_qv).all() and np.isfinite(prev_qv).all():
            cur_sum = float(cur_qv.sum())
            prior_mean = float(prev_qv.sum() / 6.0)
            if cur_sum > 0.0 and prior_mean > 0.0:
                x6 = float(math.log(cur_sum / prior_mean))
            else:
                coverage_ok = False
        else:
            coverage_ok = False
    else:
        coverage_ok = False

    # x7: spot_perp_response = s * (I_spot - I_perp) over current 4H bucket using common intersection
    x7 = float("nan")
    if f_cp >= 48:
        sl = slice(f_cp - 48, f_cp)
        common = flow.perp_valid[sl] & flow.spot_valid[sl]
        n_common = int(common.sum())
        if n_common < 48:
            coverage_ok = False
        if n_common > 0:
            pq = flow.perp_quote_volume[sl][common]
            ptb = flow.perp_taker_buy_quote_volume[sl][common]
            sq = flow.spot_quote_volume[sl][common]
            stb = flow.spot_taker_buy_quote_volume[sl][common]
            pq_sum = float(pq.sum())
            sq_sum = float(sq.sum())
            if pq_sum > 0.0 and sq_sum > 0.0:
                i_perp = (2.0 * float(ptb.sum()) - pq_sum) / pq_sum
                i_spot = (2.0 * float(stb.sum()) - sq_sum) / sq_sum
                x7 = float(side * (i_spot - i_perp))
            else:
                coverage_ok = False
    else:
        coverage_ok = False

    # x8: sync_persistence = mean fraction of completed 4H bars since entry where other two assets
    # had same-sign 4H returns as side (using strictly completed closes <= checkpoint_ms).
    others = [a for a in ASSETS if a != symbol]
    n_4h = checkpoint_h // 4
    agree = 0
    total = 0
    for j in range(1, n_4h + 1):
        t_prev = origin_ms + (j - 1) * MS_4H
        t_curr = origin_ms + j * MS_4H
        for oa in others:
            ot = tapes[oa]
            k_prev = ot.bar_index_for_open(t_prev - MS_5M)
            k_curr = ot.bar_index_for_open(t_curr - MS_5M)
            if side * (float(ot.close[k_curr]) - float(ot.close[k_prev])) > 0.0:
                agree += 1
            total += 1
    x8 = float(agree / total) if total > 0 else float("nan")

    return {
        "x1_age_fraction": x1,
        "x2_signed_move_r": x2,
        "x3_mfe_so_far_r": x3,
        "x4_mae_so_far_r": x4,
        "x5_breakout_acceptance": x5,
        "x6_volume_continuation": x6,
        "x7_spot_perp_response": x7,
        "x8_sync_persistence": x8,
        "coverage_ok": bool(coverage_ok),
        "feature_max_available_ms": int(checkpoint_ms),
    }


def _compute_path_diagnostic_row(
    *,
    origin_id: str,
    origin_group_id: int,
    symbol: str,
    side: int,
    origin_ms: int,
    cap_ms: int,
    horizon_h: int,
    exit_policy: str,
    raw_batch: int,
    same_side_batch: int,
    cost_profile: str,
    path_kind: str,
    committed_risk_usdt: Decimal,
    ticket_unit: Decimal,
    run: NativePathRun,
    tape: Tape5m,
) -> dict[str, Any]:
    """Compute strictly completed-5m-mark_close diagnostic row for path_diagnostics.parquet."""
    ep = run.episode
    b_i = committed_risk_usdt
    gross_r = float(ep.gross_usdt / b_i)
    friction_r = float((ep.fees_usdt + ep.impact_usdt) / b_i)
    funding_r = float(ep.funding_usdt / b_i)
    net_r = float(ep.net_usdt / b_i)

    # Active completed 5m mark_close bars strictly while open
    open_bars = [
        b
        for b in run.bars
        if b.signed_open_qty != 0.0 and b.mark_valid and np.isfinite(b.mark_close)
    ]
    q_e = float(ep.filled_qty)
    p_e = (
        float(run.entry_stats.entry_vwap)
        if run.entry_stats.entry_vwap is not None
        else float("nan")
    )
    b_f = float(b_i)

    mfe_r = 0.0
    mae_r = 0.0
    mfe_ms: int | None = None
    mae_ms: int | None = None
    if open_bars:
        best_g = -float("inf")
        worst_g = float("inf")
        best_ms: int | None = None
        worst_ms: int | None = None
        for b in open_bars:
            q_now = abs(b.signed_open_qty)
            g = (
                side
                * q_now
                * (b.mark_close - b.entry_vwap_to_date)
                / float(ticket_unit * D(str(q_now)))
            )
            if g > best_g:
                best_g = g
                best_ms = b.close_ms
            if g < worst_g:
                worst_g = g
                worst_ms = b.close_ms
        if best_g > 0.0:
            mfe_r = float(best_g)
            mfe_ms = best_ms
        if worst_g < 0.0:
            mae_r = float(worst_g)
            mae_ms = worst_ms
    elif run.bars and run.bars[-1].mark_valid and np.isfinite(p_e):
        # Single-bar fill+stop edge case: evaluate completed 5m mark_close of that bar
        g0 = side * q_e * (run.bars[-1].mark_close - p_e) / b_f
        if g0 > 0.0:
            mfe_r = float(g0)
            mfe_ms = run.bars[-1].close_ms
        if g0 < 0.0:
            mae_r = float(g0)
            mae_ms = run.bars[-1].close_ms

    # Post-exit continuation & pure mark price-path giveback strictly on completed 5m mark_close
    t_exit_grid = ((ep.resolution_ms + MS_5M - 1) // MS_5M) * MS_5M
    k_exit_bar = tape.bar_index_for_open(t_exit_grid - MS_5M)
    exit_mark = float(tape.m_close[k_exit_bar]) if tape.mark_valid[k_exit_bar] else float("nan")

    # Pure price-path giveback MFE - g(t_exit) separated from net giveback MFE - net_r.
    # Strictly NO net fallback when exit mark is missing (returns None).
    exit_price_r = (
        float(side * q_e * (exit_mark - p_e) / b_f)
        if (np.isfinite(exit_mark) and np.isfinite(p_e))
        else float("nan")
    )
    price_giveback_r: float | None = (
        float(mfe_r - exit_price_r) if np.isfinite(exit_price_r) else None
    )
    net_giveback_r = float(mfe_r - net_r)
    giveback_r: float | None = price_giveback_r
    giveback_ratio = (
        float(price_giveback_r / mfe_r) if (price_giveback_r is not None and mfe_r > 0.0) else None
    )
    net_giveback_ratio = float(net_giveback_r / mfe_r) if mfe_r > 0.0 else None

    def _mark_at_close(t_close_ms: int) -> float | None:
        if t_close_ms >= DEV_CUTOFF_MS or t_close_ms > tape.last_close_ms:
            return None
        k_t = tape.bar_index_for_open(t_close_ms - MS_5M)
        if not tape.mark_valid[k_t]:
            return None
        return float(tape.m_close[k_t])

    # Constrain post-exit diagnostic horizons strictly to t_exit_grid + h <= cap_ms (zero over-cap)
    post_vals: dict[str, float | None] = {}
    for h_post in (4, 8, 12, 24):
        target_ms = t_exit_grid + h_post * MS_1H
        if target_ms > cap_ms:
            post_vals[f"post_exit_{h_post}h_r"] = None
            continue
        m_t = _mark_at_close(target_ms)
        post_vals[f"post_exit_{h_post}h_r"] = (
            float(side * q_e * (m_t - exit_mark) / b_f)
            if (m_t is not None and np.isfinite(exit_mark))
            else None
        )

    if t_exit_grid >= cap_ms:
        post_to_cap: float | None = 0.0
        post_mfe: float | None = 0.0
    else:
        m_cap = _mark_at_close(cap_ms)
        post_to_cap = (
            float(side * q_e * (m_cap - exit_mark) / b_f)
            if (m_cap is not None and np.isfinite(exit_mark))
            else None
        )
        k_cap_bar = tape.bar_index_for_open(cap_ms - MS_5M)
        if np.isfinite(exit_mark) and k_cap_bar > k_exit_bar:
            sl = slice(k_exit_bar + 1, k_cap_bar + 1)
            valid_m = tape.mark_valid[sl]
            if valid_m.any():
                moves = side * q_e * (tape.m_close[sl][valid_m] - exit_mark) / b_f
                post_mfe = float(max(0.0, float(np.max(moves))))
            else:
                post_mfe = None
        else:
            post_mfe = 0.0

    return {
        "origin_id": origin_id,
        "cost_profile": cost_profile,
        "path_kind": path_kind,
        "origin_group_id": int(origin_group_id),
        "symbol": symbol,
        "side": int(side),
        "origin_ms": int(origin_ms),
        "first_fill_ms": int(ep.first_fill_ms) if ep.first_fill_ms is not None else None,
        "resolution_ms": int(ep.resolution_ms),
        "cap_ms": int(cap_ms),
        "horizon_h": int(horizon_h),
        "exit_policy": exit_policy,
        "raw_batch": int(raw_batch),
        "same_side_batch": int(same_side_batch),
        "exit_reason": ep.exit_reason,
        "gross_r": gross_r,
        "friction_r": friction_r,
        "funding_r": funding_r,
        "net_r": net_r,
        "mfe_r": mfe_r,
        "mae_r": mae_r,
        "mfe_ms": mfe_ms,
        "mae_ms": mae_ms,
        "price_giveback_r": price_giveback_r,
        "net_giveback_r": net_giveback_r,
        "giveback_r": giveback_r,
        "giveback_ratio": giveback_ratio,
        "net_giveback_ratio": net_giveback_ratio,
        **post_vals,
        "post_exit_to_cap_r": post_to_cap,
        "post_exit_mfe_r": post_mfe,
        "hard_stop_before_cap": bool(ep.stopped and ep.resolution_ms < cap_ms),
    }


def process_origin_worker(
    item: dict[str, Any],
    tapes: dict[str, Tape5m],
    flows: dict[str, Flow5m],
) -> dict[str, Any]:
    """Process one filled origin across BOTH cost profiles (FROZEN, HARD_ONLY, ONE_STEP_CF)."""
    symbol: str = item["symbol"]
    side: int = item["side"]
    origin_ms: int = item["origin_ms"]
    bar_idx: int = item["bar_idx"]
    atr_4h: Decimal = item["atr_4h"]
    exit_spec: ExtendedExitPolicySpec = item["exit_spec"]
    horizon_h: int = exit_spec.cap_hours
    exit_policy: str = exit_spec.label
    strategy_id = strategy_id_for(exit_policy)
    origin_id = make_origin_id(strategy_id, symbol, origin_ms, side)
    cap_ms = origin_ms + horizon_h * MS_1H

    tape = tapes[symbol]
    flow = flows[symbol]
    sig_close_dec = to_dec(tape.close[bar_idx - 1])
    sig_close_f = float(tape.close[bar_idx - 1])

    entry_ticket_rows: list[dict[str, Any]] = []
    path_5m_rows: list[dict[str, Any]] = []
    checkpoint_rows: list[dict[str, Any]] = []
    diag_rows: list[dict[str, Any]] = []
    cf_parity_checks: list[dict[str, Any]] = []
    first_fill_ms_ref: int | None = None
    hard_stop_ref: Decimal | None = None
    filter_ver_ref: str = ""

    for cost_profile in COSTS:
        cinfo = item["by_cost"][cost_profile]
        path: V15AssetPath = cinfo["path"]
        pre_nav: Decimal = cinfo["pre_nav"]
        requested_risk: Decimal = cinfo["requested_risk"]
        stop_px: Decimal = cinfo["stop_px"]
        planned_qty: Decimal = cinfo["planned_qty"]
        ticket_unit: Decimal = cinfo["ticket_unit"]
        ref_ep: EpisodeResult = cinfo["ref_episode"]
        sizing_basis: str = cinfo["sizing_basis"]

        frozen_run = run_path_episode_native(
            tape,
            bar_idx=bar_idx,
            side=side,
            atr_4h=atr_4h,
            exit_spec=exit_spec,
            path=path,
            cash=pre_nav,
            stop_px=stop_px,
            planned_qty=planned_qty,
            mode="FROZEN",
            record_bars=True,
            record_checkpoints=True,
        )
        # Assert bit-for-bit Decimal parity with PORT_AGG_75 baseline trade!
        assert_short72_episode_parity(
            ref_ep, frozen_run.episode, ctx=f"PATH_DIAG FROZEN {symbol} {origin_ms} {cost_profile}"
        )

        hard_run = run_path_episode_native(
            tape,
            bar_idx=bar_idx,
            side=side,
            atr_4h=atr_4h,
            exit_spec=exit_spec,
            path=path,
            cash=pre_nav,
            stop_px=stop_px,
            planned_qty=planned_qty,
            mode="HARD_ONLY",
            record_bars=True,
            record_checkpoints=True,
        )

        # Verify identical entry ticket across FROZEN and HARD_ONLY
        if frozen_run.entry_stats != hard_run.entry_stats:
            raise ResearchError(
                f"Entry ticket diverged between FROZEN and HARD_ONLY on {origin_id}"
            )

        ep_f = frozen_run.episode
        es = frozen_run.entry_stats
        committed_risk_usdt = ticket_unit * ep_f.filled_qty
        if committed_risk_usdt <= ZERO:
            raise ResearchError(f"Nonpositive committed risk on filled origin {origin_id}")

        if first_fill_ms_ref is None:
            first_fill_ms_ref = ep_f.first_fill_ms
            hard_stop_ref = stop_px
            filter_ver_ref = filter_version_for(path, origin_ms)
        elif ep_f.first_fill_ms != first_fill_ms_ref or stop_px != hard_stop_ref:
            raise ResearchError(f"Paired entry/stop mismatch across costs on {origin_id}")

        entry_ticket_rows.append(
            {
                "origin_id": origin_id,
                "cost_profile": cost_profile,
                "pre_nav": str(pre_nav),
                "requested_risk": str(requested_risk),
                "committed_risk_usdt": str(committed_risk_usdt),
                "planned_qty": str(planned_qty),
                "filled_qty": str(ep_f.filled_qty),
                "entry_vwap": str(es.entry_vwap) if es.entry_vwap is not None else None,
                "entry_reference_px": (
                    str(es.entry_reference_px) if es.entry_reference_px is not None else None
                ),
                "entry_fee_usdt": str(es.entry_fee_usdt),
                "entry_impact_usdt": str(es.entry_impact_usdt),
                "first_fill_ms": int(es.first_fill_ms) if es.first_fill_ms is not None else None,
                "last_entry_fill_ms": (
                    int(es.last_entry_fill_ms) if es.last_entry_fill_ms is not None else None
                ),
                "entry_complete": bool(es.entry_complete),
                "entry_mark_gap": bool(es.entry_mark_gap),
                "sizing_basis": sizing_basis,
            }
        )

        # Build path_5m rows for BOTH FROZEN and HARD_ONLY
        for pkind, prun in (("FROZEN", frozen_run), ("HARD_ONLY", hard_run)):
            good_bars = 0
            for idx_b, b in enumerate(prun.bars, start=1):
                f_idx = flow.bar_index_for_open(b.open_ms)
                p_qv = float(flow.perp_quote_volume[f_idx])
                p_tb = float(flow.perp_taker_buy_quote_volume[f_idx])
                s_qv = float(flow.spot_quote_volume[f_idx])
                s_tb = float(flow.spot_taker_buy_quote_volume[f_idx])
                s_gap = not bool(flow.spot_valid[f_idx])
                m_gap = not b.mark_valid
                if (not s_gap) and (not m_gap) and bool(flow.perp_valid[f_idx]):
                    good_bars += 1
                path_5m_rows.append(
                    {
                        "origin_id": origin_id,
                        "cost_profile": cost_profile,
                        "path_kind": pkind,
                        "open_ms": b.open_ms,
                        "close_ms": b.close_ms,
                        "perp_close": b.perp_close,
                        "mark_close": b.mark_close,
                        "mark_valid": b.mark_valid,
                        "perp_quote_volume": p_qv,
                        "perp_taker_buy_quote_volume": p_tb,
                        "spot_quote_volume": s_qv,
                        "spot_taker_buy_quote_volume": s_tb,
                        "signed_open_qty": b.signed_open_qty,
                        "entry_vwap_to_date": b.entry_vwap_to_date,
                        "cum_funding_usdt": b.cum_funding_usdt,
                        "cum_fees_usdt": b.cum_fees_usdt,
                        "cum_impact_usdt": b.cum_impact_usdt,
                        "path_alive": b.path_alive,
                        "stop_triggered": b.stop_triggered,
                        "exit_triggered": b.exit_triggered,
                        "exit_event": b.exit_event,
                        "mark_gap_flag": m_gap,
                        "spot_gap_flag": s_gap,
                        "coverage_fraction": float(good_bars / idx_b),
                    }
                )
            diag_rows.append(
                _compute_path_diagnostic_row(
                    origin_id=origin_id,
                    origin_group_id=origin_ms,
                    symbol=symbol,
                    side=side,
                    origin_ms=origin_ms,
                    cap_ms=cap_ms,
                    horizon_h=horizon_h,
                    exit_policy=exit_policy,
                    raw_batch=item["raw_batch"],
                    same_side_batch=item["same_side_batch"],
                    cost_profile=cost_profile,
                    path_kind=pkind,
                    committed_risk_usdt=committed_risk_usdt,
                    ticket_unit=ticket_unit,
                    run=prun,
                    tape=tape,
                )
            )

        # Build checkpoints (4H, 8H, 12H) + exact native ONE_STEP_CF labels
        hard_bars_list = list(hard_run.bars)
        for h in CHECKPOINT_HOURS:
            t_h = origin_ms + h * MS_1H
            hc = hard_run.cp_states[h]
            fc = frozen_run.cp_states[h]

            feats = compute_checkpoint_features(
                symbol=symbol,
                side=side,
                origin_ms=origin_ms,
                checkpoint_h=h,
                signal_close=sig_close_f,
                ticket_unit=float(ticket_unit),
                hard_bars_prefix=[b for b in hard_bars_list if b.close_ms <= t_h],
                tapes=tapes,
                flow=flow,
            )

            eligible_policy = bool(fc.alive and fc.action != "EXIT")
            r_exit_now: float | None = None
            r_continue: float | None = None
            delta_r: float | None = None
            exit_now_res_ms: int | None = None
            continue_res_ms: int | None = None
            label_maturity_ms: int | None = None
            label_valid = False

            if not hc.alive:
                eligible_cf = False
                if hc.action in INVALID_REASON_SET:
                    invalid_reason = hc.action
                elif hc.action == "EXITED":
                    invalid_reason = "PENDING_FLATTEN"
                else:
                    invalid_reason = "UNRESOLVED"
            else:
                exit_cf = run_path_episode_native(
                    tape,
                    bar_idx=bar_idx,
                    side=side,
                    atr_4h=atr_4h,
                    exit_spec=exit_spec,
                    path=path,
                    cash=pre_nav,
                    stop_px=stop_px,
                    planned_qty=planned_qty,
                    mode="CF_EXIT_NOW",
                    cf_checkpoint_ms=t_h,
                    record_bars=False,
                    record_checkpoints=False,
                )
                cont_cf = run_path_episode_native(
                    tape,
                    bar_idx=bar_idx,
                    side=side,
                    atr_4h=atr_4h,
                    exit_spec=exit_spec,
                    path=path,
                    cash=pre_nav,
                    stop_px=stop_px,
                    planned_qty=planned_qty,
                    mode="CF_CONTINUE",
                    cf_checkpoint_ms=t_h,
                    record_bars=False,
                    record_checkpoints=False,
                )
                # Verify exact entry ticket identity across FROZEN, HARD_ONLY, and ONE_STEP_CF
                if exit_cf.entry_stats != es or cont_cf.entry_stats != es:
                    raise ResearchError(f"ONE_STEP_CF entry ticket mismatch on {origin_id} h={h}")

                # Exact structural parity identity whenever FROZEN reached this checkpoint!
                if fc.alive:
                    if fc.action == "EXIT" and (
                        exit_cf.episode.net_usdt != ep_f.net_usdt
                        or exit_cf.episode.resolution_ms != ep_f.resolution_ms
                    ):
                        raise ResearchError(
                            f"CF_EXIT_NOW mismatch vs FROZEN EXIT on {origin_id} h={h}"
                        )
                    if fc.action == "HOLD" and (
                        cont_cf.episode.net_usdt != ep_f.net_usdt
                        or cont_cf.episode.resolution_ms != ep_f.resolution_ms
                    ):
                        raise ResearchError(
                            f"CF_CONTINUE mismatch vs FROZEN HOLD on {origin_id} h={h}"
                        )

                if exit_cf.episode.unresolved_tail or cont_cf.episode.unresolved_tail:
                    eligible_cf = False
                    invalid_reason = "UNRESOLVED"
                elif (
                    exit_cf.episode.exit_reason == "FORCED"
                    or cont_cf.episode.exit_reason == "FORCED"
                ):
                    eligible_cf = False
                    invalid_reason = "FORCED_CLOSED"
                else:
                    eligible_cf = True
                    r_exit_now_d = exit_cf.episode.net_usdt / committed_risk_usdt
                    r_continue_d = cont_cf.episode.net_usdt / committed_risk_usdt
                    delta_r_d = (
                        cont_cf.episode.net_usdt - exit_cf.episode.net_usdt
                    ) / committed_risk_usdt
                    r_exit_now = float(r_exit_now_d)
                    r_continue = float(r_continue_d)
                    delta_r = float(delta_r_d)
                    exit_now_res_ms = int(exit_cf.episode.resolution_ms)
                    continue_res_ms = int(cont_cf.episode.resolution_ms)
                    label_maturity_ms = max(exit_now_res_ms, continue_res_ms)
                    if label_maturity_ms >= DEV_CUTOFF_MS:
                        raise LookaheadError(f"CF label maturity reaches Holdout on {origin_id}")
                    label_valid = True

                    # Check Decimal cost conservation on BOTH branches
                    for bname, bep in (
                        ("EXIT_NOW", exit_cf.episode),
                        ("CONTINUE", cont_cf.episode),
                    ):
                        if (
                            bep.gross_usdt - bep.fees_usdt - bep.impact_usdt + bep.funding_usdt
                            != bep.net_usdt
                        ):
                            raise ResearchError(
                                f"Decimal conservation failure on {origin_id} {bname}"
                            )

                    feats_finite = all(
                        np.isfinite(feats[k])
                        for k in (
                            "x1_age_fraction",
                            "x2_signed_move_r",
                            "x3_mfe_so_far_r",
                            "x4_mae_so_far_r",
                            "x5_breakout_acceptance",
                            "x6_volume_continuation",
                            "x7_spot_perp_response",
                            "x8_sync_persistence",
                        )
                    )
                    if (not feats["coverage_ok"]) or (not feats_finite):
                        invalid_reason = "MISSING_REQUIRED_INPUT"
                    else:
                        invalid_reason = "NONE"

                    if fc.alive and h == 4 and len(cf_parity_checks) < 2:
                        cf_parity_checks.append(
                            {
                                "origin_id": origin_id,
                                "symbol": symbol,
                                "cost_profile": cost_profile,
                                "checkpoint_h": h,
                                "frozen_action": fc.action,
                                "matched_frozen_branch": "EXIT_NOW"
                                if fc.action == "EXIT"
                                else "CONTINUE",
                                "exit_now_net_usdt": str(exit_cf.episode.net_usdt),
                                "continue_net_usdt": str(cont_cf.episode.net_usdt),
                                "frozen_net_usdt": str(ep_f.net_usdt),
                                "delta_r": delta_r,
                            }
                        )

            assert invalid_reason in INVALID_REASON_SET
            checkpoint_rows.append(
                {
                    "origin_id": origin_id,
                    "cost_profile": cost_profile,
                    "checkpoint_h": int(h),
                    "checkpoint_ms": int(t_h),
                    "origin_group_id": int(origin_ms),
                    "symbol": symbol,
                    "side": int(side),
                    "origin_ms": int(origin_ms),
                    "cap_ms": int(cap_ms),
                    "horizon_h": int(horizon_h),
                    "exit_policy": exit_policy,
                    "eligible_cf": bool(eligible_cf),
                    "eligible_policy": bool(eligible_policy),
                    "frozen_alive": bool(fc.alive),
                    "frozen_action": fc.action,
                    "invalid_reason": invalid_reason,
                    **feats,
                    "r_exit_now": r_exit_now,
                    "r_continue": r_continue,
                    "delta_r": delta_r,
                    "exit_now_resolution_ms": exit_now_res_ms,
                    "continue_resolution_ms": continue_res_ms,
                    "label_maturity_ms": label_maturity_ms,
                    "label_valid": bool(label_valid),
                }
            )

    origin_row = {
        "origin_id": origin_id,
        "origin_group_id": int(origin_ms),
        "strategy_id": strategy_id,
        "symbol": symbol,
        "side": int(side),
        "origin_ms": int(origin_ms),
        "first_fill_ms": int(first_fill_ms_ref) if first_fill_ms_ref is not None else None,
        "cap_ms": int(cap_ms),
        "horizon_h": int(horizon_h),
        "exit_policy": exit_policy,
        "signal_close": str(sig_close_dec),
        "entry_atr": str(atr_4h),
        "hard_stop": str(hard_stop_ref) if hard_stop_ref is not None else None,
        "raw_batch": int(item["raw_batch"]),
        "same_side_batch": int(item["same_side_batch"]),
        "filled_batch": int(item["filled_batch"]),
        "source_commit": SOURCE_COMMIT_PORT_BASE,
        "tape_sha256": item["tape_sha256"],
        "filter_version": filter_ver_ref,
    }
    return {
        "origin": origin_row,
        "entry_tickets": entry_ticket_rows,
        "path_5m": path_5m_rows,
        "checkpoints": checkpoint_rows,
        "path_diagnostics": diag_rows,
        "cf_parity_checks": cf_parity_checks,
    }


def build_origin_items_from_port_runs(
    port_runs: dict[str, PortfolioResult],
    tape_sources: dict[str, str],
) -> list[dict[str, Any]]:
    """Extract the 889 paired filled origins from PORT_AGG_75 BASE_PROXY & ADVERSE_PROXY runs."""
    by_cost_trades: dict[str, dict[tuple[str, int], Trade]] = {}
    by_cost_decs: dict[str, dict[tuple[str, int], dict[str, Any]]] = {}
    for cost in COSTS:
        run = port_runs[cost]
        by_cost_trades[cost] = {
            (tr.episode.asset, tr.episode.decision_ms): tr for tr in run.trades if tr.episode.filled
        }
        by_cost_decs[cost] = {(d["asset"], d["ms"]): d for d in run.decisions}

    keys_base = set(by_cost_trades[COSTS[0]])
    keys_adv = set(by_cost_trades[COSTS[1]])
    if keys_base != keys_adv:
        raise ResearchError("PORT_AGG_75 BASE and ADVERSE filled origin sets differ")

    tape_shas = {a: tape_sha256_for(src) for a, src in tape_sources.items()}
    items: list[dict[str, Any]] = []
    for asset, ms in sorted(keys_base, key=lambda x: (x[1], x[0])):
        tr_base = by_cost_trades[COSTS[0]][(asset, ms)]
        dec_base = by_cost_decs[COSTS[0]][(asset, ms)]
        by_cost_payload: dict[str, Any] = {}
        for cost in COSTS:
            tr = by_cost_trades[cost][(asset, ms)]
            dec = by_cost_decs[cost][(asset, ms)]
            reasons = dec.get("reasons", [])
            sizing_basis = (
                "PORT_AGG_75_CLIPPED:" + "+".join(reasons) if reasons else "PORT_AGG_75_TARGET"
            )
            by_cost_payload[cost] = {
                "path": tr.ticket.path,
                "pre_nav": tr.ticket.nav,
                "requested_risk": tr.ticket.request.target,
                "stop_px": tr.ticket.stop,
                "planned_qty": tr.episode.planned_qty,
                "ticket_unit": tr.ticket.unit,
                "ref_episode": tr.episode,
                "sizing_basis": sizing_basis,
            }
        items.append(
            {
                "symbol": asset,
                "origin_ms": ms,
                "bar_idx": tr_base.ticket.signal.bar_idx,
                "side": tr_base.ticket.signal.side,
                "atr_4h": tr_base.ticket.signal.atr_4h,
                "exit_spec": tr_base.ticket.signal.exit_spec,
                "raw_batch": int(dec_base["raw_batch"]),
                "same_side_batch": int(dec_base["same_side_batch"]),
                "filled_batch": int(dec_base.get("simultaneous", 1)),
                "tape_sha256": tape_shas[asset],
                "by_cost": by_cost_payload,
            }
        )
    return items


def assign_tail_deciles(diag_df: pd.DataFrame) -> pd.DataFrame:
    """Assign deterministic 1..10 net_r decile within each (cost_profile, path_kind) group."""
    df = diag_df.copy()
    deciles = np.zeros(len(df), dtype=np.int8)
    for idx in df.groupby(["cost_profile", "path_kind"]).groups.values():
        pos = np.asarray(idx, dtype=np.int64)
        vals = df.loc[pos, "net_r"].to_numpy(dtype=np.float64)
        order = np.argsort(vals, kind="mergesort")
        ranks = np.empty(len(order), dtype=np.int64)
        ranks[order] = np.arange(len(order), dtype=np.int64)
        deciles[pos] = (1 + (ranks * 10) // len(order)).astype(np.int8)
    df["tail_decile"] = deciles
    return df


def summarize_path_diagnostics(
    origins_df: pd.DataFrame,
    tickets_df: pd.DataFrame,
    path_5m_row_count: int,
    checkpoints_df: pd.DataFrame,
    diag_df: pd.DataFrame,
) -> dict[str, Any]:
    """Compute exact gross-profit capture, post-exit continuation, early divergence, and HARD_ONLY diagnostics."""
    summary: dict[str, Any] = {
        "row_counts": {
            "origins": len(origins_df),
            "entry_tickets": len(tickets_df),
            "path_5m": int(path_5m_row_count),
            "checkpoints": len(checkpoints_df),
            "path_diagnostics": len(diag_df),
        },
        "by_cost_path": {},
        "by_exit_reason_adv_frozen": {},
        "early_divergence_adv": {},
        "checkpoint_eligibility_adv": {},
        "one_step_cf_adv": {},
    }

    for cost in COSTS:
        summary["by_cost_path"][cost] = {}
        for pkind in PATH_KINDS:
            sub = diag_df[(diag_df["cost_profile"] == cost) & (diag_df["path_kind"] == pkind)]
            pos_mfe = sub[sub["mfe_r"] > 0.0]
            gb_valid = sub["giveback_ratio"].dropna()
            winners = sub[sub["net_r"] > 0.0]
            losers = sub[sub["net_r"] <= 0.0]
            summary["by_cost_path"][cost][pkind] = {
                "trades": len(sub),
                "win_rate": float((sub["net_r"] > 0.0).mean()),
                "mean_gross_r": float(sub["gross_r"].mean()),
                "mean_friction_r": float(sub["friction_r"].mean()),
                "mean_funding_r": float(sub["funding_r"].mean()),
                "mean_net_r": float(sub["net_r"].mean()),
                "sum_net_r": float(sub["net_r"].sum()),
                "mean_mfe_r": float(sub["mfe_r"].mean()),
                "median_mfe_r": float(sub["mfe_r"].median()),
                "mean_mae_r": float(sub["mae_r"].mean()),
                "mean_giveback_r": (
                    float(sub["giveback_r"].dropna().mean())
                    if sub["giveback_r"].notna().any()
                    else None
                ),
                "mean_price_giveback_r": (
                    float(sub["price_giveback_r"].dropna().mean())
                    if "price_giveback_r" in sub.columns and sub["price_giveback_r"].notna().any()
                    else None
                ),
                "mean_net_giveback_r": (
                    float(sub["net_giveback_r"].mean())
                    if "net_giveback_r" in sub.columns
                    else float((sub["mfe_r"] - sub["net_r"]).mean())
                ),
                "mfe_capture_gross_ratio": (
                    float(sub["gross_r"].sum() / sub["mfe_r"].sum())
                    if sub["mfe_r"].sum() > 0
                    else None
                ),
                "mfe_capture_net_ratio": (
                    float(sub["net_r"].sum() / sub["mfe_r"].sum())
                    if sub["mfe_r"].sum() > 0
                    else None
                ),
                "mean_giveback_ratio_unclipped": float(gb_valid.mean()) if len(gb_valid) else None,
                "median_giveback_ratio_unclipped": float(gb_valid.median())
                if len(gb_valid)
                else None,
                "pct_positive_mfe": float(len(pos_mfe) / len(sub)) if len(sub) else None,
                "winner_mean_mfe_r": float(winners["mfe_r"].mean()) if len(winners) else None,
                "winner_mean_giveback_r": (
                    float(winners["giveback_r"].dropna().mean())
                    if len(winners) and winners["giveback_r"].notna().any()
                    else None
                ),
                "winner_median_giveback_ratio": (
                    float(winners["giveback_ratio"].dropna().median())
                    if len(winners) and winners["giveback_ratio"].notna().any()
                    else None
                ),
                "loser_mean_mfe_r": float(losers["mfe_r"].mean()) if len(losers) else None,
                "hard_stop_before_cap_count": int(sub["hard_stop_before_cap"].sum()),
                "hard_stop_before_cap_rate": float(sub["hard_stop_before_cap"].mean()),
                "diagnostic_only_note": (
                    "HARD_ONLY is uncensored diagnostic/counterfactual only, NOT a strategy claim"
                    if pkind == "HARD_ONLY"
                    else "Frozen Wave 1 baseline path"
                ),
            }

    # Detailed exit-reason breakdown on ADVERSE_PROXY FROZEN
    adv_f = diag_df[
        (diag_df["cost_profile"] == "ADVERSE_PROXY") & (diag_df["path_kind"] == "FROZEN")
    ]
    for reason, grp in adv_f.groupby("exit_reason"):
        gb = grp["giveback_ratio"].dropna()
        summary["by_exit_reason_adv_frozen"][str(reason)] = {
            "trades": len(grp),
            "win_rate": float((grp["net_r"] > 0.0).mean()),
            "mean_gross_r": float(grp["gross_r"].mean()),
            "mean_friction_r": float(grp["friction_r"].mean()),
            "mean_net_r": float(grp["net_r"].mean()),
            "sum_net_r": float(grp["net_r"].sum()),
            "mean_mfe_r": float(grp["mfe_r"].mean()),
            "mean_mae_r": float(grp["mae_r"].mean()),
            "mean_giveback_r": (
                float(grp["giveback_r"].dropna().mean())
                if grp["giveback_r"].notna().any()
                else None
            ),
            "mean_price_giveback_r": (
                float(grp["price_giveback_r"].dropna().mean())
                if "price_giveback_r" in grp.columns and grp["price_giveback_r"].notna().any()
                else None
            ),
            "mean_net_giveback_r": (
                float(grp["net_giveback_r"].mean())
                if "net_giveback_r" in grp.columns
                else float((grp["mfe_r"] - grp["net_r"]).mean())
            ),
            "median_giveback_ratio": float(gb.median()) if len(gb) else None,
            "post_exit_4h_mean_r": (
                float(grp["post_exit_4h_r"].dropna().mean())
                if grp["post_exit_4h_r"].notna().any()
                else None
            ),
            "post_exit_8h_mean_r": (
                float(grp["post_exit_8h_r"].dropna().mean())
                if grp["post_exit_8h_r"].notna().any()
                else None
            ),
            "post_exit_12h_mean_r": (
                float(grp["post_exit_12h_r"].dropna().mean())
                if grp["post_exit_12h_r"].notna().any()
                else None
            ),
            "post_exit_24h_mean_r": (
                float(grp["post_exit_24h_r"].dropna().mean())
                if grp["post_exit_24h_r"].notna().any()
                else None
            ),
            "post_exit_to_cap_mean_r": (
                float(grp["post_exit_to_cap_r"].dropna().mean())
                if grp["post_exit_to_cap_r"].notna().any()
                else None
            ),
            "post_exit_mfe_mean_r": (
                float(grp["post_exit_mfe_r"].dropna().mean())
                if grp["post_exit_mfe_r"].notna().any()
                else None
            ),
        }

    # Checkpoint eligibility, ONE_STEP_CF delta_r, and early divergence (tail winners vs X3_INVAL_4H)
    adv_cp = checkpoints_df[checkpoints_df["cost_profile"] == "ADVERSE_PROXY"].merge(
        adv_f[["origin_id", "exit_reason", "tail_decile", "net_r"]],
        on="origin_id",
        how="left",
    )
    for h in CHECKPOINT_HOURS:
        sub = adv_cp[adv_cp["checkpoint_h"] == h]
        elig = sub[sub["eligible_cf"] & sub["label_valid"]]
        f_exit = elig[elig["frozen_action"] == "EXIT"]
        f_hold = elig[elig["frozen_action"] == "HOLD"]
        summary["checkpoint_eligibility_adv"][f"{h}H"] = {
            "total": len(sub),
            "eligible_cf": int(sub["eligible_cf"].sum()),
            "eligible_policy": int(sub["eligible_policy"].sum()),
            "label_valid": int(sub["label_valid"].sum()),
            "coverage_ok": int(sub["coverage_ok"].sum()),
            "invalid_reasons": {
                str(k): int(v) for k, v in sub["invalid_reason"].value_counts().to_dict().items()
            },
        }
        summary["one_step_cf_adv"][f"{h}H"] = {
            "n_eligible_cf": len(elig),
            "mean_r_exit_now": float(elig["r_exit_now"].mean()) if len(elig) else None,
            "mean_r_continue": float(elig["r_continue"].mean()) if len(elig) else None,
            "mean_delta_r": float(elig["delta_r"].mean()) if len(elig) else None,
            "pct_delta_r_positive": float((elig["delta_r"] > 0.0).mean()) if len(elig) else None,
            "frozen_exit_n": len(f_exit),
            "frozen_exit_mean_delta_r": float(f_exit["delta_r"].mean()) if len(f_exit) else None,
            "frozen_hold_n": len(f_hold),
            "frozen_hold_mean_delta_r": float(f_hold["delta_r"].mean()) if len(f_hold) else None,
        }
        tail = elig[elig["tail_decile"] == 10]
        x3_4h = elig[elig["exit_reason"] == "X3_INVAL_4H"]
        feat_cols = (
            "x2_signed_move_r",
            "x3_mfe_so_far_r",
            "x4_mae_so_far_r",
            "x5_breakout_acceptance",
            "x6_volume_continuation",
            "x7_spot_perp_response",
            "x8_sync_persistence",
            "delta_r",
        )
        summary["early_divergence_adv"][f"{h}H"] = {
            "tail_decile_10_n": len(tail),
            "x3_inval_4h_n": len(x3_4h),
            "tail_decile_10_means": {
                c: float(tail[c].dropna().mean()) if tail[c].notna().any() else None
                for c in feat_cols
            },
            "x3_inval_4h_means": {
                c: float(x3_4h[c].dropna().mean()) if x3_4h[c].notna().any() else None
                for c in feat_cols
            },
        }

    # Explicit A1 gross headroom verdict
    adv_f_s = summary["by_cost_path"]["ADVERSE_PROXY"]["FROZEN"]
    adv_h_s = summary["by_cost_path"]["ADVERSE_PROXY"]["HARD_ONLY"]
    summary["a1_gross_headroom"] = {
        "adv_frozen_mean_mfe_r": adv_f_s["mean_mfe_r"],
        "adv_frozen_mean_gross_r": adv_f_s["mean_gross_r"],
        "adv_frozen_mean_net_r": adv_f_s["mean_net_r"],
        "adv_frozen_mean_giveback_r": adv_f_s["mean_giveback_r"],
        "adv_hard_only_mean_net_r": adv_h_s["mean_net_r"],
        "adv_hard_only_minus_frozen_net_r": adv_h_s["mean_net_r"] - adv_f_s["mean_net_r"],
        "adv_4h_frozen_exit_mean_delta_r": summary["one_step_cf_adv"]["4H"][
            "frozen_exit_mean_delta_r"
        ],
        "adv_4h_frozen_hold_mean_delta_r": summary["one_step_cf_adv"]["4H"][
            "frozen_hold_mean_delta_r"
        ],
        "verdict": (
            "MATERIAL_ML2_HEADROOM"
            if (adv_f_s["mean_giveback_r"] is not None and adv_f_s["mean_giveback_r"] >= 0.40)
            else "LIMITED_ML2_HEADROOM"
        ),
    }
    return summary


def write_parquet_strict(df: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    table = pa.Table.from_pandas(df, preserve_index=False)
    pq.write_table(table, path, compression="zstd")


__all__ = [
    "CHECKPOINT_HOURS",
    "FLOW_START_MS",
    "INVALID_REASON_ENUM",
    "INVALID_REASON_SET",
    "PATH_KINDS",
    "SOURCE_COMMIT_PORT_BASE",
    "BarSnapshot",
    "CheckpointPreState",
    "EntryExecutionStats",
    "Flow5m",
    "NativePathRun",
    "assign_tail_deciles",
    "build_origin_items_from_port_runs",
    "compute_checkpoint_features",
    "filter_version_for",
    "load_dev_flow_5m",
    "make_origin_id",
    "make_synthetic_flow",
    "process_origin_worker",
    "run_path_episode_native",
    "strategy_id_for",
    "summarize_path_diagnostics",
    "write_parquet_strict",
]
