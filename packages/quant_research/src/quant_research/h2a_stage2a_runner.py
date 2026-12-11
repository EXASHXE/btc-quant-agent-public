"""H2-A (PURE_RANGE Sweep Reclaim, 12h Primary) Stage 2A Empirical Study Runner.

Implements the owner-authorized single-arm Stage 2A empirical evaluation for
``H2ASweepReclaimStrategy`` at the **12h holding cap ONLY** (``M_global: 20 -> 21``,
``DSR_INCREMENT = +1``, ``DEV_ONLY`` SQLite, ``HOLDOUT = LOCKED``, ``holdout_reads = 0``).

Hard governance & anti-leakage invariants (fail-closed via ``ResearchError``):
- Single-arm horizon lock: strictly ``horizon_hours == 12``; ``24h`` or any other
  horizon raises ``ResearchError`` and is never evaluated, computed, or inspected.
- Read-only SQLite isolation: opens ``dev_research.sqlite`` via
  ``mode=ro&immutable=1`` with ``PRAGMA trusted_schema=OFF`` and
  ``PRAGMA query_only=ON``, rejecting any holdout path, ``SEALED_APP_ID`` header,
  ``SEALED_FINAL_HOLDOUT`` metadata role, or row with ``available_ms >= 2026-05-01T00:00:00Z``.
- Strategy immutability: invokes existing ``H2ASweepReclaimStrategy`` + Router V3
  (``State C PURE_RANGE``) unchanged; zero OI reads (``oi=()``).
- Partition separation & boundary hygiene: Package-2 ``DEV`` and ``WF1``-``WF6``
  evaluated strictly separately (never pooled), with ``121h`` purge/embargo at
  both ends of every partition and ``STRICT_COMPLETE_IN_WINDOW`` entry censoring
  (zero ``WINDOW_END`` exits, zero post-window PnL credited).
- ``BAR_MODELED_REPLAY`` fidelity disclosure: never claims observed L2 execution.
- Exact ``Decimal`` arithmetic under ``@exact``; zero binary float literals.
"""

from __future__ import annotations

import json
import sqlite3
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any

from quant_research.strategy_lab.regime_router_v3 import RegimeStateV3

from ._common import (
    DAY,
    FRAMES,
    HOUR,
    ZERO,
    D,
    ResearchError,
    decimal,
    digest,
    exact,
    timestamp,
)
from .baseline_b2 import InstrumentModel
from .causal import round_grid
from .costs import BPS, CostModel
from .data_store import APP_ID, DEV_ONLY, SEALED_APP_ID, SEALED_FINAL_HOLDOUT, MarketTape, _decode
from .exp0_admission import canonical_value, domain_digest
from .h2_sweep_reclaim import (
    H2A_ADMITTED_REGIME,
    H2A_EXIT_CAP_12H,
    H2A_SETUP_SPEC,
    H2A_STRATEGY_ID,
    H2A_VARIANT_12H_ID,
    H2A_WARMUP_BARS,
    H2ASweepReclaimStrategy,
    _conservative_unit_risk,
)
from .interfaces import Decision, EntrySignal, ExitPlan, Target, TradeIntent, TrailingRule
from .metrics import deflated_sharpe_ratio, mean, percentile, ratio, sharpe_profile
from .multi_horizon_replay import (
    REPLAY_FIDELITY_BAR_MODELED,
    REPLAY_FIDELITY_DISCLOSURE,
    TIER_3_ALL_TAKER_COSTS,
    TIER_3_ALL_TAKER_LABEL,
    aggregate_funding_reconciliation,
    audit_trade_exit,
    reconcile_trade_funding,
    reprice_trade_friction,
    scale_cost_model,
)
from .protocol_v2_diagnostics import (
    ClusterBootstrapResult,
    ClusterObservation,
    WinnerConcentrationReport,
    assign_time_clusters,
    cluster_bootstrap_expectancy,
    evaluate_winner_concentration_sensitivity,
)
from .records import Funding, Kline
from .simulator import (
    CONSERVATIVE_STOP_FIRST,
    FIXED_INITIAL_RISK,
    NEXT_BAR_OPEN,
    PreparedSignals,
    SimulationConfig,
    SimulationResult,
    Simulator,
    Trade,
)
from .validation import Window, guard_research_window, package2_plan, utc_ms

# ---------------------------------------------------------------------------
# Locked Study Constants & Governance Pin
# ---------------------------------------------------------------------------

H2A_STAGE2A_SCHEMA_VERSION = "QUANT_RESEARCH_H2A_STAGE2A_EMPIRICAL_V1"
H2A_STAGE2A_TASK_ID = "PKG-V15-H2A-STAGE2A-EMPIRICAL-20261206"
H2A_STAGE2A_REPORT_DOMAIN = "QUANT/V15/H2A/STAGE2A/EMPIRICAL_REPORT/V1"

H2A_PRIMARY_HORIZON_HOURS = 12
PURGE_EMBARGO_HOURS = 121
HOLDOUT_START_ISO = "2026-05-01T00:00:00Z"
HOLDOUT_START_MS = utc_ms(HOLDOUT_START_ISO)
WARMUP_START_MS = utc_ms("2023-09-01T00:00:00Z")

DEFAULT_DEV_SQLITE_PATH = Path("/root/.quant-research-data/dev_research.sqlite")
DEFAULT_UNIVERSE: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
DEV_PARTITION_NAME = "DEV"
WF_PARTITION_NAMES: tuple[str, ...] = ("WF1", "WF2", "WF3", "WF4", "WF5", "WF6")
ALL_PARTITION_NAMES: tuple[str, ...] = (DEV_PARTITION_NAME, *WF_PARTITION_NAMES)

M_GLOBAL_BEFORE = 20
DSR_INCREMENT = 1
M_GLOBAL_AFTER = M_GLOBAL_BEFORE + DSR_INCREMENT

DEFAULT_INITIAL_EQUITY_USDT = D("10000")
DEFAULT_TARGET_RISK_USDT = D("100")
DEFAULT_INITIAL_EQUITY_R = D("100")
DEFAULT_BOOTSTRAP_RESAMPLES = 2000
DEFAULT_BOOTSTRAP_SEED = 20261206
WIDTH_5M = FRAMES["5m"]
WIDTH_1H = FRAMES["1h"]

# Canonical tick/lot geometry: BTC 0.1/0.001, ETH 0.01/0.001, SOL 0.001/0.1
CANONICAL_INSTRUMENTS: Mapping[str, InstrumentModel] = MappingProxyType(
    {
        "BTCUSDT": InstrumentModel(
            tick=D("0.1"),
            lot_step=D("0.001"),
            minimum_notional=D("5"),
            minimum_price=D("0.1"),
            minimum_quantity=D("0.001"),
        ),
        "ETHUSDT": InstrumentModel(
            tick=D("0.01"),
            lot_step=D("0.001"),
            minimum_notional=D("5"),
            minimum_price=D("0.01"),
            minimum_quantity=D("0.001"),
        ),
        "SOLUSDT": InstrumentModel(
            tick=D("0.001"),
            lot_step=D("0.1"),
            minimum_notional=D("5"),
            minimum_price=D("0.001"),
            minimum_quantity=D("0.1"),
        ),
    }
)

# Conservative Base Cost: 5 bps taker fee + 1.5 bps slippage per side = 13 bps round-trip base.
H2A_STAGE2A_BASE_COSTS = CostModel(
    maker_fee=D("0.0005"),
    taker_fee=D("0.0005"),
    entry_slippage_bps=D("1.5"),
    exit_slippage_bps=D("1.5"),
    entry_liquidity="TAKER",
    target_liquidity="TAKER",
    exit_liquidity="TAKER",
)

# Predeclared L2 Gate Thresholds (evaluated strictly on WF1-WF6 ONLY)
L2_MIN_BASE_MEAN_R = D("0.05")
L2_MIN_STRESS_1_5X_MEAN_R = ZERO
L2_MIN_CLUSTER_12H_LOWER_80 = ZERO
L2_MIN_POSITIVE_FOLDS = 4
L2_MIN_POSITIVE_SYMBOLS = 2
L2_MIN_POSITIVE_LOSO = 3
L2_MAX_MARKED_DRAWDOWN_R = D("12")

L2_VERDICT_PASS = "L2_PASS (SHADOW_CANDIDATE)"
L2_VERDICT_FAIL = "L2_FAIL / BRANCH_1_NO_STRATEGY_CHANGE"

_CONTROL_FAMILY = "PURE_RANGE_MATCHED_NON_SWEEP_CONTROL"


# ---------------------------------------------------------------------------
# Fail-Closed Horizon, Partition & Read-Only DEV SQLite Guards
# ---------------------------------------------------------------------------


def assert_primary_12h_arm_only(horizon_hours: int) -> None:
    """Fail closed if any horizon other than the single authorized 12h arm is requested."""
    if type(horizon_hours) is not int or horizon_hours != H2A_PRIMARY_HORIZON_HOURS:
        raise ResearchError(
            f"STAGE2A_SINGLE_ARM_LOCK: only horizon_hours={H2A_PRIMARY_HORIZON_HOURS} is "
            f"authorized for {H2A_STAGE2A_TASK_ID}; got {horizon_hours!r} (24h is strictly forbidden)"
        )


def canonical_partition_windows(
    *,
    purge_embargo_hours: int = PURGE_EMBARGO_HOURS,
) -> Mapping[str, Window]:
    """Return Package-2 DEV and WF1-WF6 effective windows with symmetric purge/embargo."""
    if type(purge_embargo_hours) is not int or purge_embargo_hours < H2A_PRIMARY_HORIZON_HOURS:
        raise ResearchError(
            f"purge_embargo_hours must be an int >= {H2A_PRIMARY_HORIZON_HOURS}, got {purge_embargo_hours!r}"
        )
    pad_ms = purge_embargo_hours * HOUR
    cal_windows = package2_plan().config.calendar_windows
    mapping: dict[str, Window] = {}
    for idx, name in enumerate(ALL_PARTITION_NAMES):
        raw = cal_windows[idx]
        eff = Window(raw.start_ms + pad_ms, raw.end_ms - pad_ms)
        guard_research_window(eff.start_ms, eff.end_ms)
        if eff.end_ms > HOLDOUT_START_MS:
            raise ResearchError(f"Partition {name} exceeds holdout boundary {HOLDOUT_START_ISO}")
        mapping[name] = eff
    return MappingProxyType(mapping)


def assert_dev_only_sqlite_path(db_path: str | Path) -> Path:
    """Fail closed if a SQLite path references or contains Final Holdout data."""
    resolved = Path(db_path).expanduser().resolve()
    if "holdout" in resolved.name.casefold():
        raise ResearchError(
            f"HOLDOUT_LOCKED: forbidden holdout filename rejected fail-closed: {resolved}"
        )
    if not resolved.exists() or not resolved.is_file():
        raise ResearchError(f"DEV_ONLY SQLite file not found: {resolved}")
    with resolved.open("rb") as fh:
        header = fh.read(72)
    if not header.startswith(b"SQLite format 3\x00"):
        raise ResearchError(f"File is not a SQLite 3 database: {resolved}")
    app_id = int.from_bytes(header[68:72], "big")
    if app_id == SEALED_APP_ID:
        raise ResearchError(
            f"HOLDOUT_LOCKED: SEALED_FINAL_HOLDOUT application_id rejected fail-closed: {resolved}"
        )
    if app_id != APP_ID:
        raise ResearchError(
            f"Unexpected SQLite application_id={hex(app_id)} (expected {hex(APP_ID)}): {resolved}"
        )
    return resolved


@dataclass(frozen=True, slots=True)
class LoadedDevDataset:
    """Read-only DEV_ONLY tapes and provenance metadata with explicit holdout guard counters."""

    db_path: str
    store_role: str
    store_end_ms: int
    holdout_reads: int
    oi_rows_read: int
    max_observed_available_ms: int
    row_counts_by_symbol: Mapping[str, Mapping[str, int]]
    tapes: Mapping[str, MarketTape]


def load_dev_only_tapes(
    db_path: str | Path = DEFAULT_DEV_SQLITE_PATH,
    *,
    symbols: Sequence[str] = DEFAULT_UNIVERSE,
    warmup_start_ms: int = WARMUP_START_MS,
    end_ms: int = HOLDOUT_START_MS,
) -> LoadedDevDataset:
    """Load strictly pre-holdout OHLC + funding tapes from DEV_ONLY SQLite (mode=ro&immutable=1).

    Never reads OI (``oi=()``) and physically rejects any holdout store or post-cutoff row.
    """
    resolved = assert_dev_only_sqlite_path(db_path)
    timestamp(warmup_start_ms)
    timestamp(end_ms)
    if end_ms > HOLDOUT_START_MS or warmup_start_ms >= end_ms:
        raise ResearchError(
            f"HOLDOUT_LOCKED: requested range [{warmup_start_ms}, {end_ms}) violates "
            f"DEV_ONLY cutoff <= {HOLDOUT_START_ISO}"
        )
    ordered_symbols = tuple(sorted(set(symbols)))
    if not ordered_symbols:
        raise ResearchError("At least one symbol is required")

    uri = f"{resolved.as_uri()}?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("PRAGMA query_only=ON")
        found_app_id = conn.execute("PRAGMA application_id").fetchone()[0]
        if found_app_id == SEALED_APP_ID:
            raise ResearchError("HOLDOUT_LOCKED: SEALED_FINAL_HOLDOUT rejected fail-closed")
        if found_app_id != APP_ID:
            raise ResearchError(f"Unsupported SQLite application_id={hex(found_app_id)}")

        meta_rows = conn.execute("SELECT key, value FROM store_metadata").fetchall()
        metadata = {str(row["key"]): str(row["value"]) for row in meta_rows}
        role = metadata.get("role", DEV_ONLY)
        if role == SEALED_FINAL_HOLDOUT or role != DEV_ONLY:
            raise ResearchError(
                f"HOLDOUT_LOCKED: SQLite store role must be {DEV_ONLY!r}, got {role!r}"
            )
        store_end_ms = int(metadata["end_ms"]) if "end_ms" in metadata else end_ms
        if store_end_ms > HOLDOUT_START_MS:
            raise ResearchError(
                f"HOLDOUT_LOCKED: SQLite store end_ms={store_end_ms} exceeds {HOLDOUT_START_MS}"
            )

        # Verify zero post-holdout rows (available_ms > HOLDOUT_START_MS) exist in klines/funding.
        # Note: bars opening before 2026-05-01T00:00:00Z close at available_ms == HOLDOUT_START_MS;
        # our SELECT still strictly filters available_ms < end_ms (<= HOLDOUT_START_MS).
        holdout_kline_count = conn.execute(
            "SELECT COUNT(*) FROM klines WHERE available_ms > ?", (HOLDOUT_START_MS,)
        ).fetchone()[0]
        holdout_funding_count = conn.execute(
            "SELECT COUNT(*) FROM funding WHERE available_ms > ?", (HOLDOUT_START_MS,)
        ).fetchone()[0]
        if holdout_kline_count > 0 or holdout_funding_count > 0:
            raise ResearchError(
                f"HOLDOUT_LOCKED: store contains post-cutoff rows "
                f"(klines={holdout_kline_count}, funding={holdout_funding_count})"
            )

        max_seen_ms = 0
        tapes: dict[str, MarketTape] = {}
        row_counts: dict[str, Mapping[str, int]] = {}
        frames_needed = ("5m", "15m", "1h", "4h", "1d")

        for symbol in ordered_symbols:
            bars_by_frame: dict[str, tuple[Kline, ...]] = {}
            counts: dict[str, int] = {}
            for frame in frames_needed:
                rows = conn.execute(
                    "SELECT * FROM klines WHERE symbol=? AND frame=? "
                    "AND available_ms>=? AND available_ms<? ORDER BY available_ms",
                    (symbol, frame, warmup_start_ms, end_ms),
                ).fetchall()
                decoded = tuple(_decode("klines", r) for r in rows)
                if decoded and decoded[-1].available_ms >= HOLDOUT_START_MS:
                    raise ResearchError("HOLDOUT_LOCKED: post-cutoff kline encountered")
                if decoded:
                    max_seen_ms = max(max_seen_ms, decoded[-1].available_ms)
                bars_by_frame[frame] = decoded
                counts[frame] = len(decoded)

            f_rows = conn.execute(
                "SELECT * FROM funding WHERE symbol=? AND available_ms>=? AND available_ms<? "
                "ORDER BY available_ms",
                (symbol, warmup_start_ms, end_ms),
            ).fetchall()
            decoded_funding = tuple(_decode("funding", r) for r in f_rows)
            if decoded_funding and decoded_funding[-1].available_ms >= HOLDOUT_START_MS:
                raise ResearchError("HOLDOUT_LOCKED: post-cutoff funding row encountered")
            if decoded_funding:
                max_seen_ms = max(max_seen_ms, decoded_funding[-1].available_ms)
            counts["funding"] = len(decoded_funding)
            counts["oi"] = 0

            tapes[symbol] = MarketTape(
                symbol=symbol,
                bars=MappingProxyType(bars_by_frame),
                funding=decoded_funding,
                oi=(),
            )
            row_counts[symbol] = MappingProxyType(counts)
    finally:
        conn.close()

    return LoadedDevDataset(
        db_path=str(resolved),
        store_role=role,
        store_end_ms=store_end_ms,
        holdout_reads=0,
        oi_rows_read=0,
        max_observed_available_ms=max_seen_ms,
        row_counts_by_symbol=MappingProxyType(row_counts),
        tapes=MappingProxyType(tapes),
    )


# ---------------------------------------------------------------------------
# Internal Exact Statistics, MTM Drawdown & DSR Helpers
# ---------------------------------------------------------------------------


@exact
def _adverse_net_pnl_and_r(
    trade: Trade,
    *,
    funding_multiplier: Decimal = D(1),
) -> tuple[Decimal, Decimal, Decimal]:
    """Return ``(adverse_net_pnl, adverse_net_r, adverse_funding_debit)`` for one trade."""
    rec = reconcile_trade_funding(trade)
    adverse_debit = rec.adverse_funding_debit_usdt * funding_multiplier
    adverse_net_pnl = trade.gross_pnl - trade.fees - trade.slippage - adverse_debit
    return adverse_net_pnl, adverse_net_pnl / trade.initial_risk, adverse_debit


@exact
def compute_cvar_05(values: Sequence[Decimal]) -> Decimal | None:
    """Mean of the worst 5% of observations with fractional boundary weighting."""
    sample = sorted(decimal(v) for v in values)
    n = len(sample)
    if n == 0:
        return None
    tail = D("0.05") * D(n)
    whole = int(tail)
    frac = tail - whole
    if whole == 0:
        return sample[0]
    total = sum(sample[:whole], ZERO)
    if frac > 0 and whole < n:
        total += sample[whole] * frac
    return total / tail


@exact
def summarize_r_distribution(
    values: Sequence[Decimal],
    *,
    signed_values: Sequence[Decimal] | None = None,
) -> dict[str, Any]:
    """Compute exact distribution metrics over trade-level R values."""
    sample = tuple(decimal(v) for v in values)
    n = len(sample)
    if n == 0:
        return {
            "trade_count": 0,
            "mean_net_r": None,
            "sum_net_r": ZERO,
            "win_count": 0,
            "loss_count": 0,
            "flat_count": 0,
            "win_rate": None,
            "avg_win_r": None,
            "avg_loss_r": None,
            "payoff_ratio": None,
            "profit_factor": None,
            "profit_factor_unbounded": False,
            "median_r": None,
            "p10_r": None,
            "p90_r": None,
            "cvar_05_r": None,
            "worst_trade_r": None,
            "best_trade_r": None,
            "signed_mean_net_r": None,
            "signed_sum_net_r": ZERO,
        }
    ordered = sorted(sample)
    total_r = sum(sample, ZERO)
    wins = [v for v in sample if v > ZERO]
    losses = [v for v in sample if v < ZERO]
    flats = n - len(wins) - len(losses)
    gross_wins = sum(wins, ZERO)
    gross_losses = -sum(losses, ZERO)
    avg_win = mean(wins)
    avg_loss = mean(losses)
    payoff = ratio(avg_win, -avg_loss) if (avg_win is not None and avg_loss is not None and avg_loss < ZERO) else None
    signed_sample = tuple(decimal(v) for v in signed_values) if signed_values is not None else sample
    signed_sum = sum(signed_sample, ZERO)
    return {
        "trade_count": n,
        "mean_net_r": total_r / D(n),
        "sum_net_r": total_r,
        "win_count": len(wins),
        "loss_count": len(losses),
        "flat_count": flats,
        "win_rate": D(len(wins)) / D(n),
        "avg_win_r": avg_win,
        "avg_loss_r": avg_loss,
        "payoff_ratio": payoff,
        "profit_factor": ratio(gross_wins, gross_losses),
        "profit_factor_unbounded": bool(gross_wins > ZERO and gross_losses == ZERO),
        "median_r": percentile(ordered, D("0.50")),
        "p10_r": percentile(ordered, D("0.10")),
        "p90_r": percentile(ordered, D("0.90")),
        "cvar_05_r": compute_cvar_05(sample),
        "worst_trade_r": ordered[0],
        "best_trade_r": ordered[-1],
        "signed_mean_net_r": signed_sum / D(len(signed_sample)) if signed_sample else None,
        "signed_sum_net_r": signed_sum,
    }


@exact
def compute_mtm_and_realized_portfolio_risk(
    trades: Sequence[Trade],
    *,
    tapes: Mapping[str, MarketTape],
    windows: Sequence[Window],
    initial_equity_r: Decimal = DEFAULT_INITIAL_EQUITY_R,
    trial_count_m_global: int = M_GLOBAL_AFTER,
) -> dict[str, Any]:
    """Compute MARK_TO_MARKET_5M_CLOSE daily R equity, marked DD, realized DD & DSR profile.

    Admitted UTC dates are strictly the union of calendar days covered by ``windows``,
    leaving interfold purge/embargo dates unobserved in Bartlett autocorrelation.
    Uses conservative adverse-only funding debits on the primary R basis.
    """
    ordered = tuple(
        sorted(trades, key=lambda row: (row.closed_ms, row.intent.entry.symbol, row.opened.time_ms))
    )
    admitted_days = sorted(
        {
            day
            for win in windows
            for day in range(win.start_ms // DAY, (win.end_ms - 1) // DAY + 1)
        }
    )

    cash_r_by_time: dict[int, Decimal] = defaultdict(lambda: ZERO)
    daily_cash_r: dict[int, Decimal] = defaultdict(lambda: ZERO)
    for trade in ordered:
        risk = trade.initial_risk
        sign = trade.intent.entry.sign
        entry_flow = -trade.opened.fee / risk
        cash_r_by_time[trade.opened.time_ms] += entry_flow
        daily_cash_r[trade.opened.time_ms // DAY] += entry_flow
        for f_row in trade.funding:
            if f_row.cashflow < ZERO:
                flow = f_row.cashflow / risk
                cash_r_by_time[f_row.time_ms] += flow
                daily_cash_r[f_row.time_ms // DAY] += flow
        for x_row in trade.exits:
            flow = (sign * (x_row.price - trade.opened.price) * x_row.quantity - x_row.fee) / risk
            cash_r_by_time[x_row.time_ms] += flow
            daily_cash_r[x_row.time_ms // DAY] += flow

    # Realized cash-flow drawdown in R space (exact event timestamps).
    eq_r = peak_r = realized_max_dd_r = ZERO
    for _, flow in sorted(cash_r_by_time.items()):
        eq_r += flow
        peak_r = max(peak_r, eq_r)
        realized_max_dd_r = max(realized_max_dd_r, peak_r - eq_r)

    # Mark-to-market unrealized R at each UTC midnight cut (last 5m close before cut).
    bars_by_symbol = {sym: tape.bars.get("5m", ()) for sym, tape in tapes.items()}
    marks: dict[tuple[str, int], Decimal] = {}
    unrealized_r: dict[int, Decimal] = defaultdict(lambda: ZERO)
    for trade in ordered:
        sym = trade.intent.entry.symbol
        sign = trade.intent.entry.sign
        remaining = trade.opened.quantity
        exit_index = 0
        for day in range(trade.opened.time_ms // DAY, trade.closed_ms // DAY):
            cut = (day + 1) * DAY
            while exit_index < len(trade.exits) and trade.exits[exit_index].time_ms < cut:
                remaining -= trade.exits[exit_index].quantity
                exit_index += 1
            if remaining <= ZERO:
                break
            key = (sym, day)
            if key not in marks:
                bars = bars_by_symbol.get(sym, ())
                idx = bisect_left(bars, cut, key=lambda bar: bar.available_ms) - 1
                if idx < 0 or bars[idx].close_ms != cut - WIDTH_5M:
                    raise ResearchError(f"Missing 5m mark for {sym} before UTC cut {cut}")
                marks[key] = bars[idx].close
            unrealized_r[day] += sign * remaining * (marks[key] - trade.opened.price) / trade.initial_risk

    balance_r = previous_r = peak_mtm_r = initial_equity_r
    marked_max_dd_r = ZERO
    marked_max_dd_pct = ZERO
    returns_r: list[Decimal] = []
    daily_r_changes: list[Decimal] = []
    valid_returns = True

    for day in admitted_days:
        balance_r += daily_cash_r[day]
        marked_eq_r = balance_r + unrealized_r[day]
        peak_mtm_r = max(peak_mtm_r, marked_eq_r)
        dd_r = peak_mtm_r - marked_eq_r
        marked_max_dd_r = max(marked_max_dd_r, dd_r)
        if peak_mtm_r > ZERO:
            marked_max_dd_pct = max(marked_max_dd_pct, dd_r * D(100) / peak_mtm_r)
        daily_r_changes.append(marked_eq_r - previous_r)
        if previous_r > ZERO:
            returns_r.append((marked_eq_r - previous_r) / previous_r)
        else:
            valid_returns = False
        previous_r = marked_eq_r

    profile = (
        sharpe_profile(returns_r, day_indices=admitted_days)
        if (valid_returns and admitted_days)
        else None
    )
    annualized_sharpe = (
        profile["sharpe"] * D(365).sqrt()
        if (profile is not None and profile["sharpe"] is not None)
        else None
    )
    dsr_global = (
        deflated_sharpe_ratio(profile, (), trial_count_m_global)
        if profile is not None
        else None
    )
    psr_zero_benchmark = (
        deflated_sharpe_ratio(profile, (), 1)["value"]
        if profile is not None
        else None
    )

    return {
        "basis": "MARK_TO_MARKET_5M_CLOSE",
        "initial_equity_r": initial_equity_r,
        "admitted_utc_days": len(admitted_days),
        "ending_marked_equity_r": previous_r,
        "marked_max_drawdown_r": marked_max_dd_r,
        "marked_max_drawdown_percent": marked_max_dd_pct,
        "realized_max_drawdown_r": realized_max_dd_r,
        "daily_sharpe_profile": profile,
        "annualized_mtm_sharpe": annualized_sharpe,
        "psr_vs_zero_benchmark": psr_zero_benchmark,
        "dsr_m_global": {
            "trial_count": trial_count_m_global,
            "value": None if dsr_global is None else dsr_global["value"],
            "benchmark_daily_sharpe": None
            if dsr_global is None
            else dsr_global["benchmark_daily_sharpe"],
            "observed_trial_sharpes": 0 if dsr_global is None else dsr_global["observed_trial_sharpes"],
            "status": (
                "AVAILABLE"
                if (dsr_global is not None and dsr_global["value"] is not None)
                else "UNAVAILABLE_INSUFFICIENT_COMPATIBLE_MARKED_SHARPE_SUMMARIES"
            ),
            "n_eff_days": None if profile is None else profile["n_eff_days"],
        },
        "nonzero_mtm_days": sum(1 for chg in daily_r_changes if chg != ZERO),
    }


@exact
def compute_dependence_bootstrap(
    observations: Sequence[ClusterObservation],
    *,
    gap_hours: int,
    resamples: int = DEFAULT_BOOTSTRAP_RESAMPLES,
    seed: int = DEFAULT_BOOTSTRAP_SEED,
) -> dict[str, Any]:
    """Synchronized cross-symbol cluster-bootstrap with +1 finite-sample p-value correction."""
    clustered = assign_time_clusters(
        observations,
        cluster_window_ms=gap_hours * HOUR,
        mode="CONNECTED_GAP",
    )
    res: ClusterBootstrapResult = cluster_bootstrap_expectancy(
        clustered,
        resamples=resamples,
        seed=seed,
        confidence_levels=(D("0.60"), D("0.80"), D("0.95")),
    )
    # Also compute IID SE and variance-based design-effect n_eff alongside Kish cluster K_eff.
    n = res.observation_count
    rs = [obs.net_r for obs in clustered]
    se_iid: Decimal | None = None
    n_eff_deff: Decimal | None = None
    if n >= 2:
        avg = sum(rs, ZERO) / D(n)
        var_iid = sum(((v - avg) ** 2 for v in rs), ZERO) / D(n - 1)
        se_iid = (var_iid / D(n)).sqrt()
        if res.bootstrap_se_r is not None and res.bootstrap_se_r > ZERO and var_iid > ZERO:
            raw_neff = var_iid / (res.bootstrap_se_r ** 2)
            n_eff_deff = min(D(n), raw_neff)

    return {
        "gap_hours": gap_hours,
        "observation_count": n,
        "cluster_count_K": res.cluster_count,
        "n_eff_kish": res.effective_cluster_count,
        "n_eff_deff": n_eff_deff,
        "min_cluster_size": res.min_cluster_size,
        "max_cluster_size": res.max_cluster_size,
        "point_expectancy_r": res.point_expectancy_r,
        "bootstrap_mean_r": res.bootstrap_mean_r,
        "bootstrap_se_r": res.bootstrap_se_r,
        "iid_se_r": se_iid,
        "lower_80_ci": res.intervals["0.80"]["lower"],  # 10th percentile (two-sided 80% CI lower)
        "upper_80_ci": res.intervals["0.80"]["upper"],  # 90th percentile
        "lower_80_one_sided": res.intervals["0.60"]["lower"],  # 20th percentile (one-sided 80% lower)
        "ci_95_lower": res.intervals["0.95"]["lower"],  # 2.5th percentile
        "ci_95_upper": res.intervals["0.95"]["upper"],  # 97.5th percentile
        "one_sided_p_value_plus_one": res.one_sided_p_value,
        "resamples": res.resamples,
        "seed": res.seed,
        "sparse_cluster_warning": res.sparse_cluster_warning,
        "insufficient_clusters": res.insufficient_clusters,
        "uncertainty_disclosure": res.uncertainty_disclosure,
    }


@exact
def compute_top3_concentration(
    trade_records: Sequence[tuple[str, str, int, Decimal]],
) -> dict[str, Any]:
    """Compute Protocol V2 L1WO/L2WO + explicit Top-3 trade concentration sensitivity."""
    net_rs = tuple(row[3] for row in trade_records)
    sol_a3: WinnerConcentrationReport = evaluate_winner_concentration_sensitivity(net_rs)
    positives = sorted((row for row in trade_records if row[3] > ZERO), key=lambda r: (-r[3], r[2], r[0]))
    top3 = positives[:3]
    n = len(trade_records)
    total_r = sum(net_rs, ZERO)
    gross_pos = sum((row[3] for row in positives), ZERO)
    top3_sum = sum((row[3] for row in top3), ZERO)
    drop3 = len(top3)
    l3wo_n = n - drop3
    l3wo_sum = total_r - top3_sum if l3wo_n > 0 else None
    l3wo_mean = (l3wo_sum / D(l3wo_n)) if (l3wo_sum is not None and l3wo_n > 0) else None
    return {
        "sol_a3_report": sol_a3.to_canonical_dict(),
        "top3_trades": [
            {
                "signal_id": sig_id,
                "symbol": sym,
                "decision_ms": dec_ms,
                "net_r": val,
            }
            for sig_id, sym, dec_ms, val in top3
        ],
        "top3_sum_r": top3_sum,
        "top3_share_of_net_r": (top3_sum / total_r) if total_r > ZERO else None,
        "top3_share_of_gross_wins": (top3_sum / gross_pos) if gross_pos > ZERO else None,
        "l3wo_trade_count": l3wo_n,
        "l3wo_sum_r": l3wo_sum,
        "l3wo_expectancy_r": l3wo_mean,
    }


def _exit_reason_breakdown(trades: Sequence[Trade]) -> dict[str, Any]:
    """Categorize TP / SL / 12h time-exit and staged partial exit outcomes."""
    terminal_counts: dict[str, int] = defaultdict(int)
    path_counts: dict[str, int] = defaultdict(int)
    tp1_hits = 0
    tp2_hits = 0
    hard_stop_full = 0
    time_exit_no_tp = 0
    window_end_count = 0
    for trade in trades:
        audit = audit_trade_exit(trade)
        reasons = audit.exit_reasons
        terminal = reasons[-1]
        terminal_counts[terminal] += 1
        path_key = "+".join(reasons)
        path_counts[path_key] += 1
        has_tp1 = "TP1" in reasons
        has_tp2 = "TP2" in reasons
        tp1_hits += int(has_tp1)
        tp2_hits += int(has_tp2)
        if audit.window_end_censored:
            window_end_count += 1
        if not has_tp1 and audit.hard_stop_exit:
            hard_stop_full += 1
        if not has_tp1 and audit.time_exit:
            time_exit_no_tp += 1
    return {
        "total_trades": len(trades),
        "tp1_reached_count": tp1_hits,
        "tp2_reached_count": tp2_hits,
        "hard_stop_without_tp1_count": hard_stop_full,
        "time_exit_12h_without_tp1_count": time_exit_no_tp,
        "window_end_count": window_end_count,
        "terminal_reason_counts": dict(sorted(terminal_counts.items())),
        "full_exit_path_counts": dict(sorted(path_counts.items())),
    }


# ---------------------------------------------------------------------------
# Per-Partition Signal Scan & Causal Matched Non-Sweep Control Builder
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _PureRangeNonSweepCandidate:
    symbol: str
    partition: str
    decision_ms: int
    ref_close: Decimal
    atr_1h: Decimal
    recent_funding: tuple[Decimal, ...]


@dataclass(frozen=True, slots=True)
class _PartitionSymbolScan:
    partition: str
    symbol: str
    window: Window
    prepared: PreparedSignals
    evaluated_1h_bars: int
    regime_bar_counts: Mapping[str, int]
    raw_executable_count: int
    horizon_eligible_12h_count: int
    horizon_eligible_5m_delay_12h_count: int
    executable_signal_times_ms: tuple[int, ...]
    signal_stop_atr_mult_by_id: Mapping[str, Decimal]
    non_sweep_pure_range_candidates: tuple[_PureRangeNonSweepCandidate, ...]


def _scan_partition_symbol(
    *,
    partition: str,
    window: Window,
    tape: MarketTape,
    instrument: InstrumentModel,
    cost_model: CostModel,
) -> _PartitionSymbolScan:
    """Single causal pass over 1h boundaries in ``window`` using untouched H2ASweepReclaimStrategy."""
    strategy = H2ASweepReclaimStrategy(
        horizon_hours=H2A_PRIMARY_HORIZON_HOURS,
        instrument=instrument,
        cost_model=cost_model,
    )
    warmup = dict(strategy.spec.warmup_bars)
    decisions: list[Decision] = []
    regime_counts: dict[str, int] = defaultdict(int)
    exec_times: list[int] = []
    stop_mult_by_id: dict[str, Decimal] = {}
    non_sweep_candidates: list[_PureRangeNonSweepCandidate] = []

    evaluated_1h = 0
    raw_exec = 0
    eligible_12h = 0
    eligible_5m_12h = 0
    hold_ms = H2A_PRIMARY_HORIZON_HOURS * HOUR

    previous = None
    for bar in tape.execution_bars(window.start_ms, window.end_ms):
        now = bar.close_ms
        gap = previous is not None and bar.open_ms != previous
        previous = now
        if gap:
            strategy.reset(tape.symbol)
            decisions.append(Decision(tape.symbol, now, "DATA_GAP", ("MISSING_5M_EXECUTION_BAR",)))
        if not strategy.accepts_decision_time(now):
            continue
        evaluated_1h += 1
        market = tape.slice(now, warmup_bars=warmup)
        diag = strategy.evaluate_with_diagnostics(market)
        if diag.regime_state is not None:
            regime_counts[diag.regime_state] += 1
        for dec in diag.decisions:
            decisions.append(dec)

        if diag.code == "EXECUTABLE" and diag.decisions and diag.decisions[0].intent is not None:
            raw_exec += 1
            exec_times.append(now)
            if now + hold_ms < window.end_ms:
                eligible_12h += 1
            if now + WIDTH_5M + hold_ms < window.end_ms:
                eligible_5m_12h += 1
            sig_id = diag.decisions[0].intent.entry.signal_id
            if diag.nominal_risk is not None and diag.atr_1h is not None and diag.atr_1h > ZERO:
                stop_mult_by_id[sig_id] = diag.nominal_risk / diag.atr_1h
        elif (
            diag.code == "NO_SETUP"
            and diag.regime_state == H2A_ADMITTED_REGIME.value
            and diag.atr_1h is not None
            and diag.atr_1h > ZERO
            and now + WIDTH_5M + hold_ms < window.end_ms
            and len(market.funding) >= H2A_WARMUP_BARS["funding"]
        ):
            h1_bars = market.bars.get("1h", ())
            if h1_bars and h1_bars[-1].close_ms == now:
                non_sweep_candidates.append(
                    _PureRangeNonSweepCandidate(
                        symbol=tape.symbol,
                        partition=partition,
                        decision_ms=now,
                        ref_close=h1_bars[-1].close,
                        atr_1h=diag.atr_1h,
                        recent_funding=tuple(
                            row.rate for row in market.funding[-H2A_WARMUP_BARS["funding"] :]
                        ),
                    )
                )

    prepared = PreparedSignals(
        start_ms=window.start_ms,
        end_ms=window.end_ms,
        symbols=(tape.symbol,),
        spec_hash=strategy.spec.spec_hash,
        decisions=tuple(sorted(decisions, key=lambda r: (r.decision_ms, r.symbol))),
        warmup_bars=warmup,
    )
    return _PartitionSymbolScan(
        partition=partition,
        symbol=tape.symbol,
        window=window,
        prepared=prepared,
        evaluated_1h_bars=evaluated_1h,
        regime_bar_counts=MappingProxyType(dict(sorted(regime_counts.items()))),
        raw_executable_count=raw_exec,
        horizon_eligible_12h_count=eligible_12h,
        horizon_eligible_5m_delay_12h_count=eligible_5m_12h,
        executable_signal_times_ms=tuple(exec_times),
        signal_stop_atr_mult_by_id=MappingProxyType(stop_mult_by_id),
        non_sweep_pure_range_candidates=tuple(non_sweep_candidates),
    )


@exact
def _build_matched_control_intent(
    *,
    candidate: _PureRangeNonSweepCandidate,
    matched_signal_id: str,
    direction: str,
    stop_atr_mult: Decimal,
    instrument: InstrumentModel,
    cost_model: CostModel,
) -> TradeIntent | None:
    """Build a causal non-sweep TradeIntent with identical H2-A 12h stop/TP/trail/cost semantics."""
    sign = 1 if direction == "LONG" else -1
    setup = H2A_SETUP_SPEC
    exit_cap = H2A_EXIT_CAP_12H
    tick = instrument.tick
    ref_entry = candidate.ref_close
    atr_1h = candidate.atr_1h

    bounded_mult = min(max(stop_atr_mult, setup.min_stop_atr_mult), setup.max_stop_atr_mult)
    raw_stop = ref_entry - sign * bounded_mult * atr_1h
    hard_stop = round_grid(raw_stop, tick, up=(sign < 0))
    nominal_risk = sign * (ref_entry - hard_stop)
    if hard_stop <= ZERO or nominal_risk <= ZERO:
        return None

    entry_low = round_grid(ref_entry * (D(1) - setup.entry_band_bps / BPS), tick, up=False)
    entry_high = round_grid(ref_entry * (D(1) + setup.entry_band_bps / BPS), tick, up=True)
    if entry_low <= ZERO or entry_low > entry_high:
        return None

    risk_per_base = _conservative_unit_risk(
        ref_entry=ref_entry,
        hard_stop=hard_stop,
        sign=sign,
        costs=cost_model,
        funding_rates=candidate.recent_funding,
        max_hold_hours=exit_cap.max_hold_hours,
        funding_floor_rate=exit_cap.funding_floor_rate,
    )
    if risk_per_base <= ZERO:
        return None

    tp1_price = round_grid(
        ref_entry + sign * exit_cap.tp1_r_multiple * nominal_risk,
        tick,
        up=(sign < 0),
    )
    tp2_price = round_grid(
        ref_entry + sign * exit_cap.tp2_r_multiple * nominal_risk,
        tick,
        up=(sign < 0),
    )
    if (
        tp1_price <= ZERO
        or tp2_price <= ZERO
        or sign * (tp1_price - ref_entry) <= ZERO
        or sign * (tp2_price - tp1_price) <= ZERO
    ):
        return None

    control_signal_id = digest(
        [
            _CONTROL_FAMILY,
            matched_signal_id,
            candidate.symbol,
            direction,
            candidate.decision_ms,
            format(hard_stop, "f"),
        ]
    )
    entry = EntrySignal(
        signal_id=control_signal_id,
        symbol=candidate.symbol,
        decision_ms=candidate.decision_ms,
        direction=direction,
        family=_CONTROL_FAMILY,
        regime=H2A_ADMITTED_REGIME.value,
        entry_low=entry_low,
        entry_high=entry_high,
        expires_ms=candidate.decision_ms + setup.entry_expiry_hours * HOUR,
    )
    trailing = TrailingRule(
        activate_after_target="TP1",
        breakeven_on_activate=exit_cap.breakeven_after_tp1,
        trail_frame=exit_cap.trail_frame,
        atr_period=exit_cap.trail_atr_period,
        atr_multiplier=exit_cap.trail_atr_multiplier,
        include_confirmed_pivot=False,
        pivot_buffer_atr=ZERO,
        tick=tick,
    )
    exit_plan = ExitPlan(
        hard_stop=hard_stop,
        targets=(
            Target("TP1", tp1_price, exit_cap.tp1_fraction),
            Target("TP2", tp2_price, exit_cap.tp2_fraction),
        ),
        risk_per_base=risk_per_base,
        max_hold_ms=exit_cap.max_hold_hours * HOUR,
        trailing=trailing,
    )
    return TradeIntent(entry, exit_plan, entry_invalidation_price=hard_stop)


def _run_matched_nonsweep_control_for_partition_symbol(
    *,
    scan: _PartitionSymbolScan,
    h2a_trades: Sequence[Trade],
    tape: MarketTape,
    instrument: InstrumentModel,
    base_config: SimulationConfig,
) -> dict[str, Any]:
    """Match each filled H2-A trade to the nearest strictly causal prior non-sweep PURE_RANGE bar.

    Strict matching invariants:
    - Same partition, same symbol, same direction, same State C (PURE_RANGE).
    - Strictly prior: ``t_control <= t_h2a_decision - 12h`` (zero future-state lookahead and
      zero overlapping holding path with the treatment trade).
    - Non-sweep separation: ``|t_control - t_any_h2a_signal| > 12h`` (control holding window never
      overlaps any H2-A sweep event on the same symbol).
    - Disjoint control windows: selected control timestamps are separated by ``>= 12h`` so no
      two control trades collide or occupy each other in ``Simulator``.
    - If no valid strictly prior candidate exists, record as unmatched transparently without
      forcing an invalid match.
    """
    hold_ms = H2A_PRIMARY_HORIZON_HOURS * HOUR
    # Pre-filter candidates strictly separated (> 12h) from ALL H2-A executable signals on symbol.
    eligible_pool = [
        cand
        for cand in scan.non_sweep_pure_range_candidates
        if all(abs(cand.decision_ms - sig_ms) > hold_ms for sig_ms in scan.executable_signal_times_ms)
    ]

    used_control_times: list[int] = []
    matched_decisions: list[Decision] = []
    pair_map: dict[str, Trade] = {}  # control_signal_id -> h2a Trade
    unmatched_count = 0

    ordered_h2a = sorted(h2a_trades, key=lambda t: (t.intent.entry.decision_ms, t.intent.entry.signal_id))
    for trade in ordered_h2a:
        dec_ms = trade.intent.entry.decision_ms
        direction = trade.intent.entry.direction
        sig_id = trade.intent.entry.signal_id
        stop_mult = scan.signal_stop_atr_mult_by_id.get(sig_id, D("1.0"))

        # Search nearest strictly prior non-overlapping eligible candidate (t_c <= dec_ms - 12h).
        chosen: _PureRangeNonSweepCandidate | None = None
        for cand in reversed(eligible_pool):
            if cand.decision_ms > dec_ms - hold_ms:
                continue
            if any(abs(cand.decision_ms - used_ms) < hold_ms + WIDTH_5M for used_ms in used_control_times):
                continue
            intent = _build_matched_control_intent(
                candidate=cand,
                matched_signal_id=sig_id,
                direction=direction,
                stop_atr_mult=stop_mult,
                instrument=instrument,
                cost_model=base_config.costs,
            )
            if intent is not None:
                chosen = cand
                used_control_times.append(cand.decision_ms)
                pair_map[intent.entry.signal_id] = trade
                matched_decisions.append(
                    Decision(
                        symbol=scan.symbol,
                        decision_ms=cand.decision_ms,
                        code="EXECUTABLE",
                        reasons=("MATCHED_NON_SWEEP_PURE_RANGE_CONTROL",),
                        episode_id=intent.entry.signal_id,
                        intent=intent,
                    )
                )
                break
        if chosen is None:
            unmatched_count += 1

    if not matched_decisions:
        return {
            "h2a_fills_attempted": len(ordered_h2a),
            "matched_candidates_scheduled": 0,
            "unmatched_no_prior_candidate": unmatched_count,
            "control_complete_fills": 0,
            "control_canceled_or_censored": 0,
            "paired_records": (),
        }

    prepared_ctrl = PreparedSignals(
        start_ms=scan.window.start_ms,
        end_ms=scan.window.end_ms,
        symbols=(scan.symbol,),
        spec_hash=digest([_CONTROL_FAMILY, scan.partition, scan.symbol]),
        decisions=tuple(sorted(matched_decisions, key=lambda r: (r.decision_ms, r.symbol))),
        warmup_bars=dict(scan.prepared.warmup_bars),
    )
    ctrl_res = Simulator(base_config, censor_window_entries=True).run((tape,), prepared=prepared_ctrl)
    for c_trade in ctrl_res.trades:
        if c_trade.closed_ms >= scan.window.end_ms or c_trade.exits[-1].reason == "WINDOW_END":
            raise ResearchError("STRICT_COMPLETE_IN_WINDOW violated in matched non-sweep control")

    paired_records: list[dict[str, Any]] = []
    for c_trade in ctrl_res.trades:
        c_sig = c_trade.intent.entry.signal_id
        h_trade = pair_map[c_sig]
        _, h_adv_r, _ = _adverse_net_pnl_and_r(h_trade)
        _, c_adv_r, _ = _adverse_net_pnl_and_r(c_trade)
        paired_records.append(
            {
                "partition": scan.partition,
                "symbol": scan.symbol,
                "direction": h_trade.intent.entry.direction,
                "h2a_signal_id": h_trade.intent.entry.signal_id,
                "h2a_decision_ms": h_trade.intent.entry.decision_ms,
                "control_signal_id": c_sig,
                "control_decision_ms": c_trade.intent.entry.decision_ms,
                "h2a_adverse_net_r": h_adv_r,
                "control_adverse_net_r": c_adv_r,
                "mechanism_increment_r": h_adv_r - c_adv_r,
                "h2a_signed_net_r": h_trade.net_r,
                "control_signed_net_r": c_trade.net_r,
            }
        )

    return {
        "h2a_fills_attempted": len(ordered_h2a),
        "matched_candidates_scheduled": len(matched_decisions),
        "unmatched_no_prior_candidate": unmatched_count,
        "control_complete_fills": len(ctrl_res.trades),
        "control_canceled_or_censored": len(matched_decisions) - len(ctrl_res.trades),
        "paired_records": tuple(paired_records),
    }


# ---------------------------------------------------------------------------
# Partition-Group Aggregation (DEV Strictly Separate from WF1-WF6)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _PartitionRunBundle:
    partition: str
    window: Window
    scans_by_symbol: Mapping[str, _PartitionSymbolScan]
    primary_results_by_symbol: Mapping[str, SimulationResult]
    delay0_results_by_symbol: Mapping[str, SimulationResult]
    control_by_symbol: Mapping[str, dict[str, Any]]


@exact
def _aggregate_partition_group(
    *,
    group_name: str,
    bundles: Sequence[_PartitionRunBundle],
    tapes: Mapping[str, MarketTape],
    symbols: Sequence[str],
    resamples: int,
    seed: int,
    trial_count_m_global: int,
) -> dict[str, Any]:
    """Aggregate complete funnel, primary economics, stresses, bootstrap, MTM/DSR, breakdowns & control."""
    all_primary_trades: list[tuple[str, Trade]] = []
    all_delay0_trades: list[tuple[str, Trade]] = []

    evaluated_1h_bars = 0
    regime_bar_counts: dict[str, int] = defaultdict(int)
    raw_executable = 0
    horizon_eligible_12h = 0
    horizon_eligible_5m_12h = 0
    censored_entries = 0
    canceled_entries = 0
    suppressed_entries = 0
    occupancy_suppressed = 0
    ambiguous_intrabar = 0
    data_gaps = 0

    delay0_censored = 0
    delay0_canceled = 0
    delay0_suppressed = 0

    ctrl_attempted = 0
    ctrl_scheduled = 0
    ctrl_unmatched = 0
    ctrl_complete = 0
    ctrl_canceled = 0
    all_paired_records: list[dict[str, Any]] = []

    windows = tuple(b.window for b in bundles)

    for bundle in bundles:
        for sym in symbols:
            scan = bundle.scans_by_symbol[sym]
            res_p = bundle.primary_results_by_symbol[sym]
            res_d0 = bundle.delay0_results_by_symbol[sym]
            ctrl = bundle.control_by_symbol[sym]

            evaluated_1h_bars += scan.evaluated_1h_bars
            for reg_k, reg_v in scan.regime_bar_counts.items():
                regime_bar_counts[reg_k] += reg_v
            raw_executable += scan.raw_executable_count
            horizon_eligible_12h += scan.horizon_eligible_12h_count
            horizon_eligible_5m_12h += scan.horizon_eligible_5m_delay_12h_count

            censored_entries += res_p.censored_entry_count
            canceled_entries += res_p.canceled_entry_count
            suppressed_entries += res_p.suppressed_entry_count
            occupancy_suppressed += res_p.occupancy_suppression_count
            ambiguous_intrabar += res_p.ambiguous_intrabar_count
            data_gaps += res_p.data_gap_count

            delay0_censored += res_d0.censored_entry_count
            delay0_canceled += res_d0.canceled_entry_count
            delay0_suppressed += res_d0.suppressed_entry_count

            for tr in res_p.trades:
                all_primary_trades.append((bundle.partition, tr))
            for tr in res_d0.trades:
                all_delay0_trades.append((bundle.partition, tr))

            ctrl_attempted += ctrl["h2a_fills_attempted"]
            ctrl_scheduled += ctrl["matched_candidates_scheduled"]
            ctrl_unmatched += ctrl["unmatched_no_prior_candidate"]
            ctrl_complete += ctrl["control_complete_fills"]
            ctrl_canceled += ctrl["control_canceled_or_censored"]
            all_paired_records.extend(ctrl["paired_records"])

    all_primary_trades.sort(
        key=lambda item: (item[1].closed_ms, item[1].intent.entry.symbol, item[1].opened.time_ms)
    )
    primary_trades_only = tuple(tr for _, tr in all_primary_trades)
    delay0_trades_only = tuple(tr for _, tr in all_delay0_trades)

    # Hard STRICT_COMPLETE_IN_WINDOW verification.
    for part_name, tr in all_primary_trades:
        win = next(b.window for b in bundles if b.partition == part_name)
        if tr.closed_ms >= win.end_ms or tr.exits[-1].reason == "WINDOW_END":
            raise ResearchError(
                f"STRICT_COMPLETE_IN_WINDOW violated in {group_name}/{part_name}: "
                f"closed_ms={tr.closed_ms}, end_ms={win.end_ms}, reason={tr.exits[-1].reason}"
            )
        if tr.intent.entry.regime != H2A_ADMITTED_REGIME.value:
            raise ResearchError(f"Non-PURE_RANGE trade leaked into H2-A: {tr.intent.entry.regime}")

    # Primary adverse-funding net R series + signed reconciliation.
    primary_adverse_rs: list[Decimal] = []
    primary_signed_rs: list[Decimal] = []
    trade_conc_rows: list[tuple[str, str, int, Decimal]] = []
    cluster_obs: list[ClusterObservation] = []

    for _, tr in all_primary_trades:
        _, adv_r, _ = _adverse_net_pnl_and_r(tr)
        primary_adverse_rs.append(adv_r)
        primary_signed_rs.append(tr.net_r)
        trade_conc_rows.append(
            (tr.intent.entry.signal_id, tr.intent.entry.symbol, tr.intent.entry.decision_ms, adv_r)
        )
        cluster_obs.append(
            ClusterObservation(
                observation_id=tr.intent.entry.signal_id,
                cluster_id="UNASSIGNED",
                timestamp_ms=tr.intent.entry.decision_ms,
                net_r=adv_r,
                symbol=tr.intent.entry.symbol,
            )
        )

    primary_metrics = summarize_r_distribution(primary_adverse_rs, signed_values=primary_signed_rs)
    funding_rec = aggregate_funding_reconciliation(primary_trades_only)
    exit_breakdown = _exit_reason_breakdown(primary_trades_only)
    portfolio_risk = compute_mtm_and_realized_portfolio_risk(
        primary_trades_only,
        tapes=tapes,
        windows=windows,
        initial_equity_r=DEFAULT_INITIAL_EQUITY_R,
        trial_count_m_global=trial_count_m_global,
    )

    # Predeclared Stress Suite:
    # 1. 1.5x friction/slippage + 1.5x adverse funding (fixed episodes)
    # 2. 2.0x friction/slippage + 2.0x adverse funding (fixed episodes)
    # 3. Tier-3 all-taker 18 bps RT + 1.0x adverse funding (fixed episodes)
    # 4. +5m (primary) vs +0m (next-bar open) execution delay sensitivity
    stress_1_5x_costs = scale_cost_model(H2A_STAGE2A_BASE_COSTS, D("1.5"))
    stress_2_0x_costs = scale_cost_model(H2A_STAGE2A_BASE_COSTS, D("2.0"))

    def _reprice_stress(scaled_costs: CostModel, funding_mult: Decimal, label: str) -> dict[str, Any]:
        adv_rs = []
        sgn_rs = []
        total_fees = ZERO
        total_slip = ZERO
        total_adv_fund = ZERO
        for tr in primary_trades_only:
            rep = reprice_trade_friction(tr, scaled_costs)
            _, adv_r, adv_debit = _adverse_net_pnl_and_r(rep, funding_multiplier=funding_mult)
            adv_rs.append(adv_r)
            sgn_rs.append(rep.net_r)
            total_fees += rep.fees
            total_slip += rep.slippage
            total_adv_fund += adv_debit
        dist = summarize_r_distribution(adv_rs, signed_values=sgn_rs)
        return {
            "label": label,
            "funding_multiplier": funding_mult,
            "fees_usdt": total_fees,
            "slippage_usdt": total_slip,
            "adverse_funding_debit_usdt": total_adv_fund,
            **dist,
        }

    delay0_adverse_rs = [_adverse_net_pnl_and_r(tr)[1] for tr in delay0_trades_only]
    delay0_signed_rs = [tr.net_r for tr in delay0_trades_only]
    p_ids = {tr.intent.entry.signal_id for tr in primary_trades_only}
    d0_ids = {tr.intent.entry.signal_id for tr in delay0_trades_only}

    stresses = {
        "friction_1_5x": _reprice_stress(stress_1_5x_costs, D("1.5"), "1.5x_friction_slippage_adverse_funding"),
        "friction_2_0x": _reprice_stress(stress_2_0x_costs, D("2.0"), "2.0x_friction_slippage_adverse_funding"),
        TIER_3_ALL_TAKER_LABEL: _reprice_stress(
            TIER_3_ALL_TAKER_COSTS, D("1.0"), "tier3_all_taker_18bps_rt_1x_adverse_funding"
        ),
        "delay_0m_next_bar_open": {
            "label": "delay_0m_next_bar_open_base_costs",
            "entry_delay_bars": 0,
            "censored_entries": delay0_censored,
            "canceled_entries": delay0_canceled,
            "suppressed_entries": delay0_suppressed,
            "shared_signal_fills_with_5m": len(p_ids & d0_ids),
            "only_5m_fills": len(p_ids - d0_ids),
            "only_0m_fills": len(d0_ids - p_ids),
            **summarize_r_distribution(delay0_adverse_rs, signed_values=delay0_signed_rs),
        },
    }

    # Dependence-Aware Cluster Bootstrap (4h-gap & 12h-gap)
    bootstrap_4h = compute_dependence_bootstrap(
        cluster_obs, gap_hours=4, resamples=resamples, seed=seed
    )
    bootstrap_12h = compute_dependence_bootstrap(
        cluster_obs, gap_hours=12, resamples=resamples, seed=seed
    )

    # Breakdowns: per-symbol, per-fold, 3 LOSO subsets, LONG vs SHORT, top-3 concentration
    by_symbol: dict[str, Any] = {}
    for sym in symbols:
        sym_adv = [
            _adverse_net_pnl_and_r(tr)[1]
            for _, tr in all_primary_trades
            if tr.intent.entry.symbol == sym
        ]
        sym_sgn = [tr.net_r for _, tr in all_primary_trades if tr.intent.entry.symbol == sym]
        by_symbol[sym] = summarize_r_distribution(sym_adv, signed_values=sym_sgn)

    by_fold: dict[str, Any] = {}
    for bundle in bundles:
        f_adv = [
            _adverse_net_pnl_and_r(tr)[1]
            for part_name, tr in all_primary_trades
            if part_name == bundle.partition
        ]
        f_sgn = [tr.net_r for part_name, tr in all_primary_trades if part_name == bundle.partition]
        by_fold[bundle.partition] = summarize_r_distribution(f_adv, signed_values=f_sgn)

    loso: dict[str, Any] = {}
    for omitted in symbols:
        sub_adv = [
            _adverse_net_pnl_and_r(tr)[1]
            for _, tr in all_primary_trades
            if tr.intent.entry.symbol != omitted
        ]
        sub_sgn = [tr.net_r for _, tr in all_primary_trades if tr.intent.entry.symbol != omitted]
        loso[f"excl_{omitted}"] = summarize_r_distribution(sub_adv, signed_values=sub_sgn)

    by_direction: dict[str, Any] = {}
    for direction in ("LONG", "SHORT"):
        dir_adv = [
            _adverse_net_pnl_and_r(tr)[1]
            for _, tr in all_primary_trades
            if tr.intent.entry.direction == direction
        ]
        dir_sgn = [tr.net_r for _, tr in all_primary_trades if tr.intent.entry.direction == direction]
        by_direction[direction] = summarize_r_distribution(dir_adv, signed_values=dir_sgn)

    concentration = compute_top3_concentration(trade_conc_rows)

    # Matched Non-Sweep Control (Mechanism Attribution)
    paired_h2a_rs = [rec["h2a_adverse_net_r"] for rec in all_paired_records]
    paired_ctrl_rs = [rec["control_adverse_net_r"] for rec in all_paired_records]
    paired_diff_rs = [rec["mechanism_increment_r"] for rec in all_paired_records]
    paired_cluster_obs = [
        ClusterObservation(
            observation_id=rec["h2a_signal_id"],
            cluster_id="UNASSIGNED",
            timestamp_ms=rec["h2a_decision_ms"],
            net_r=rec["mechanism_increment_r"],
            symbol=rec["symbol"],
        )
        for rec in all_paired_records
    ]
    matched_control = {
        "matching_rule": (
            "Nearest strictly causal prior non-sweep State C (PURE_RANGE) 1h bar in same "
            "partition & same symbol (t_ctrl <= t_h2a - 12h, |t_ctrl - any_h2a_signal| > 12h, "
            "disjoint 12h control windows), identical direction, ATR-scaled stop/TP/trail/12h-cap, "
            "+5m delay, base 13bp RT cost & adverse funding."
        ),
        "h2a_complete_fills": ctrl_attempted,
        "matched_candidates_scheduled": ctrl_scheduled,
        "unmatched_no_prior_candidate": ctrl_unmatched,
        "control_complete_fills": ctrl_complete,
        "control_canceled_or_censored": ctrl_canceled,
        "matched_pair_coverage": ratio(D(len(all_paired_records)), D(ctrl_attempted)),
        "matched_h2a_subset": summarize_r_distribution(paired_h2a_rs),
        "matched_nonsweep_control": summarize_r_distribution(paired_ctrl_rs),
        "mechanism_increment_h2a_minus_control": summarize_r_distribution(paired_diff_rs),
        "mechanism_increment_cluster_4h": compute_dependence_bootstrap(
            paired_cluster_obs, gap_hours=4, resamples=resamples, seed=seed
        ),
        "mechanism_increment_cluster_12h": compute_dependence_bootstrap(
            paired_cluster_obs, gap_hours=12, resamples=resamples, seed=seed
        ),
    }

    funnel = {
        "evaluated_1h_bars": evaluated_1h_bars,
        "regime_1h_bar_counts": dict(sorted(regime_bar_counts.items())),
        "pure_range_state_c_1h_bars": regime_bar_counts.get(RegimeStateV3.PURE_RANGE.value, 0),
        "excluded_state_e_1h_bars": regime_bar_counts.get(
            RegimeStateV3.TRANSITION_OR_DRIFTING_RANGE.value, 0
        ),
        "raw_executable_signals": raw_executable,
        "horizon_eligible_12h_signals": horizon_eligible_12h,
        "horizon_eligible_5m_delay_12h_signals": horizon_eligible_5m_12h,
        "complete_fills": len(primary_trades_only),
        "fill_rate_vs_raw_executable": ratio(D(len(primary_trades_only)), D(raw_executable)),
        "censored_window_boundary_entries": censored_entries,
        "canceled_delay_or_band_entries": canceled_entries,
        "suppressed_entries": suppressed_entries,
        "occupancy_suppressed_entries": occupancy_suppressed,
        "ambiguous_intrabar_conflicts": ambiguous_intrabar,
        "execution_data_gaps": data_gaps,
        "exit_reason_breakdown": exit_breakdown,
    }

    return {
        "partition_group": group_name,
        "partitions": [b.partition for b in bundles],
        "funnel": funnel,
        "primary_economics": primary_metrics,
        "funding_reconciliation": canonical_value(funding_rec),
        "portfolio_risk_and_dsr": portfolio_risk,
        "stress_suite": stresses,
        "dependence_bootstrap": {
            "cluster_4h_gap": bootstrap_4h,
            "cluster_12h_gap": bootstrap_12h,
        },
        "robustness": {
            "by_symbol": by_symbol,
            "by_fold": by_fold,
            "loso": loso,
            "by_direction": by_direction,
            "top3_concentration": concentration,
        },
        "matched_nonsweep_control": matched_control,
    }


# ---------------------------------------------------------------------------
# Predeclared L2 Decision Gate (Evaluated Strictly on WF1-WF6 ONLY)
# ---------------------------------------------------------------------------


@exact
def evaluate_h2a_l2_gate(wf_summary: Mapping[str, Any]) -> dict[str, Any]:
    """Evaluate the predeclared L2 Decision Gate strictly on WF1-WF6 ONLY."""
    if wf_summary.get("partition_group") != "WF1-WF6":
        raise ResearchError(
            f"Predeclared L2 gate must be evaluated strictly on 'WF1-WF6', got {wf_summary.get('partition_group')!r}"
        )

    base_mean_r = wf_summary["primary_economics"]["mean_net_r"]
    stress_1_5x_mean_r = wf_summary["stress_suite"]["friction_1_5x"]["mean_net_r"]
    cluster_12h = wf_summary["dependence_bootstrap"]["cluster_12h_gap"]
    lower_80_ci = cluster_12h["lower_80_ci"]
    lower_80_one_sided = cluster_12h["lower_80_one_sided"]
    marked_dd_r = wf_summary["portfolio_risk_and_dsr"]["marked_max_drawdown_r"]

    by_fold = wf_summary["robustness"]["by_fold"]
    by_symbol = wf_summary["robustness"]["by_symbol"]
    loso = wf_summary["robustness"]["loso"]

    positive_folds = sum(
        1 for row in by_fold.values() if row["mean_net_r"] is not None and row["mean_net_r"] > ZERO
    )
    positive_symbols = sum(
        1 for row in by_symbol.values() if row["mean_net_r"] is not None and row["mean_net_r"] > ZERO
    )
    positive_loso = sum(
        1 for row in loso.values() if row["mean_net_r"] is not None and row["mean_net_r"] > ZERO
    )

    c1_base = base_mean_r is not None and base_mean_r >= L2_MIN_BASE_MEAN_R
    c1_stress = stress_1_5x_mean_r is not None and stress_1_5x_mean_r > L2_MIN_STRESS_1_5X_MEAN_R
    c1_pass = c1_base and c1_stress

    # Use conservative two-sided 80% CI lower bound (10th percentile) per Protocol V2;
    # also record one-sided 80% lower bound (20th percentile) transparently.
    c2_pass = (
        lower_80_ci is not None
        and not cluster_12h["insufficient_clusters"]
        and lower_80_ci > L2_MIN_CLUSTER_12H_LOWER_80
    )

    c3_folds = positive_folds >= L2_MIN_POSITIVE_FOLDS
    c3_symbols = positive_symbols >= L2_MIN_POSITIVE_SYMBOLS
    c3_loso = positive_loso >= L2_MIN_POSITIVE_LOSO
    c3_pass = c3_folds and c3_symbols and c3_loso

    c4_pass = marked_dd_r is not None and marked_dd_r <= L2_MAX_MARKED_DRAWDOWN_R

    checks = {
        "criterion_1_base_ge_0_05R_and_1_5x_gt_0": {
            "passed": c1_pass,
            "base_mean_net_r": base_mean_r,
            "threshold_base_min_r": L2_MIN_BASE_MEAN_R,
            "base_passed": c1_base,
            "stress_1_5x_mean_net_r": stress_1_5x_mean_r,
            "threshold_stress_1_5x_gt": L2_MIN_STRESS_1_5X_MEAN_R,
            "stress_1_5x_passed": c1_stress,
        },
        "criterion_2_cluster_12h_lower_80_gt_0": {
            "passed": c2_pass,
            "cluster_12h_lower_80_ci": lower_80_ci,
            "cluster_12h_lower_80_one_sided_p20": lower_80_one_sided,
            "threshold_gt": L2_MIN_CLUSTER_12H_LOWER_80,
            "insufficient_clusters": cluster_12h["insufficient_clusters"],
        },
        "criterion_3_consistency_folds_symbols_loso": {
            "passed": c3_pass,
            "positive_wf_folds": positive_folds,
            "total_wf_folds": len(by_fold),
            "folds_passed": c3_folds,
            "positive_symbols": positive_symbols,
            "total_symbols": len(by_symbol),
            "symbols_passed": c3_symbols,
            "positive_loso_subsets": positive_loso,
            "total_loso_subsets": len(loso),
            "loso_passed": c3_loso,
        },
        "criterion_4_marked_max_drawdown_le_12R": {
            "passed": c4_pass,
            "marked_max_drawdown_r": marked_dd_r,
            "realized_max_drawdown_r": wf_summary["portfolio_risk_and_dsr"]["realized_max_drawdown_r"],
            "threshold_max_r": L2_MAX_MARKED_DRAWDOWN_R,
        },
    }
    failed = tuple(name for name, body in checks.items() if not body["passed"])
    all_passed = len(failed) == 0
    return {
        "evaluated_partition_scope": "WF1-WF6",
        "dev_excluded_from_gate": True,
        "passed": all_passed,
        "verdict": L2_VERDICT_PASS if all_passed else L2_VERDICT_FAIL,
        "failed_criteria": list(failed),
        "checks": checks,
    }


# ---------------------------------------------------------------------------
# End-to-End Runners (Tape-Based for Unit Tests + SQLite-Based Empirical)
# ---------------------------------------------------------------------------


@exact
def evaluate_h2a_stage2a_from_tapes(
    *,
    tapes: Mapping[str, MarketTape],
    partition_windows: Mapping[str, Window],
    horizon_hours: int = H2A_PRIMARY_HORIZON_HOURS,
    instruments: Mapping[str, InstrumentModel] = CANONICAL_INSTRUMENTS,
    base_costs: CostModel = H2A_STAGE2A_BASE_COSTS,
    resamples: int = DEFAULT_BOOTSTRAP_RESAMPLES,
    seed: int = DEFAULT_BOOTSTRAP_SEED,
    provenance: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run H2-A 12h Stage 2A evaluation on validated tapes with DEV and WF1-WF6 strictly separated."""
    assert_primary_12h_arm_only(horizon_hours)
    ordered_symbols = tuple(sorted(tapes.keys()))
    if not ordered_symbols:
        raise ResearchError("Expected non-empty symbol tapes")
    for sym in ordered_symbols:
        if sym not in instruments:
            raise ResearchError(f"Missing InstrumentModel geometry for symbol {sym!r}")
        if tapes[sym].oi:
            raise ResearchError(
                f"H2-A is strictly price-only (requires_oi=False); tape for {sym!r} must have empty oi"
            )

    # Validate zero holdout overlap across all partition windows.
    for part_name, win in partition_windows.items():
        if "HOLDOUT" in part_name.upper():
            raise ResearchError(f"HOLDOUT_LOCKED: forbidden partition {part_name!r}")
        guard_research_window(win.start_ms, win.end_ms)

    def _run_partition(part_name: str, win: Window) -> _PartitionRunBundle:
        scans: dict[str, _PartitionSymbolScan] = {}
        primary_res: dict[str, SimulationResult] = {}
        delay0_res: dict[str, SimulationResult] = {}
        controls: dict[str, dict[str, Any]] = {}

        base_cfg = SimulationConfig(
            start_ms=win.start_ms,
            end_ms=win.end_ms,
            costs=base_costs,
            initial_equity_usdt=DEFAULT_INITIAL_EQUITY_USDT,
            intrabar_policy=CONSERVATIVE_STOP_FIRST,
            execution_mode=NEXT_BAR_OPEN,
            entry_delay_bars=1,  # +5m entry execution delay (primary)
            sizing_mode=FIXED_INITIAL_RISK,
            target_risk_usdt=DEFAULT_TARGET_RISK_USDT,
            funding_multiplier=D(1),
        )
        delay0_cfg = replace(base_cfg, entry_delay_bars=0)  # +0m next-bar open sensitivity

        for sym in ordered_symbols:
            tape = tapes[sym]
            inst = instruments[sym]
            scan = _scan_partition_symbol(
                partition=part_name,
                window=win,
                tape=tape,
                instrument=inst,
                cost_model=base_costs,
            )
            scans[sym] = scan
            res_p = Simulator(base_cfg, censor_window_entries=True).run((tape,), prepared=scan.prepared)
            res_d0 = Simulator(delay0_cfg, censor_window_entries=True).run((tape,), prepared=scan.prepared)
            primary_res[sym] = res_p
            delay0_res[sym] = res_d0
            controls[sym] = _run_matched_nonsweep_control_for_partition_symbol(
                scan=scan,
                h2a_trades=res_p.trades,
                tape=tape,
                instrument=inst,
                base_config=base_cfg,
            )

        return _PartitionRunBundle(
            partition=part_name,
            window=win,
            scans_by_symbol=MappingProxyType(scans),
            primary_results_by_symbol=MappingProxyType(primary_res),
            delay0_results_by_symbol=MappingProxyType(delay0_res),
            control_by_symbol=MappingProxyType(controls),
        )

    dev_bundles = [
        _run_partition(DEV_PARTITION_NAME, partition_windows[DEV_PARTITION_NAME])
    ] if DEV_PARTITION_NAME in partition_windows else []

    wf_names_present = [name for name in WF_PARTITION_NAMES if name in partition_windows]
    wf_bundles = [_run_partition(name, partition_windows[name]) for name in wf_names_present]

    dev_summary = (
        _aggregate_partition_group(
            group_name="DEV",
            bundles=dev_bundles,
            tapes=tapes,
            symbols=ordered_symbols,
            resamples=resamples,
            seed=seed,
            trial_count_m_global=M_GLOBAL_AFTER,
        )
        if dev_bundles
        else None
    )
    wf_summary = (
        _aggregate_partition_group(
            group_name="WF1-WF6",
            bundles=wf_bundles,
            tapes=tapes,
            symbols=ordered_symbols,
            resamples=resamples,
            seed=seed,
            trial_count_m_global=M_GLOBAL_AFTER,
        )
        if wf_bundles
        else None
    )

    l2_gate = evaluate_h2a_l2_gate(wf_summary) if wf_summary is not None else None

    payload: dict[str, Any] = {
        "schema_version": H2A_STAGE2A_SCHEMA_VERSION,
        "task_id": H2A_STAGE2A_TASK_ID,
        "governance": {
            "study_id": "H2-A",
            "strategy_id": H2A_STRATEGY_ID,
            "variant_id": H2A_VARIANT_12H_ID,
            "horizon_hours": H2A_PRIMARY_HORIZON_HOURS,
            "evaluated_24h_arm": False,
            "setup_sha256": H2A_SETUP_SPEC.setup_sha256,
            "exit_cap_12h_sha256": H2A_EXIT_CAP_12H.exit_cap_sha256,
            "admitted_v3_state": H2A_ADMITTED_REGIME.value,
            "m_global_before": M_GLOBAL_BEFORE,
            "dsr_increment": DSR_INCREMENT,
            "m_global_after": M_GLOBAL_AFTER,
            "holdout_status": "LOCKED",
            "holdout_reads": 0,
            "trade_mode": "DISABLED",
            "b2_status": "FROZEN",
            "s9_status": "DEFAULT_OFF",
            "governance_ceiling": "SHADOW_ONLY",
            "dev_wf_strictly_separated": True,
            "window_boundary_policy": "STRICT_COMPLETE_IN_WINDOW",
            "purge_embargo_hours": PURGE_EMBARGO_HOURS,
            "replay_mode": REPLAY_FIDELITY_BAR_MODELED,
            "observed_l2_execution": False,
            "replay_fidelity_disclosure": REPLAY_FIDELITY_DISCLOSURE,
        },
        "execution_spec": {
            "universe": list(ordered_symbols),
            "instruments": {
                sym: {
                    "tick": instruments[sym].tick,
                    "lot_step": instruments[sym].lot_step,
                }
                for sym in ordered_symbols
            },
            "base_cost_model": {
                "taker_fee": base_costs.taker_fee,
                "entry_slippage_bps": base_costs.entry_slippage_bps,
                "exit_slippage_bps": base_costs.exit_slippage_bps,
                "round_trip_bps": (
                    (base_costs.taker_fee * BPS + base_costs.entry_slippage_bps)
                    + (base_costs.taker_fee * BPS + base_costs.exit_slippage_bps)
                ),
                "entry_liquidity": base_costs.entry_liquidity,
                "target_liquidity": base_costs.target_liquidity,
                "exit_liquidity": base_costs.exit_liquidity,
                "funding_basis": "CAUSAL_ADVERSE_ONLY_PRIMARY_WITH_SIGNED_RECONCILIATION",
                "intrabar_policy": CONSERVATIVE_STOP_FIRST,
                "primary_entry_delay_bars": 1,
                "primary_entry_delay_minutes": 5,
            },
            "partition_windows_ms": {
                name: {"start_ms": win.start_ms, "end_ms": win.end_ms}
                for name, win in partition_windows.items()
            },
        },
        "provenance": dict(provenance or {}),
        "dev": dev_summary,
        "wf1_wf6": wf_summary,
        "l2_decision_gate": l2_gate,
    }
    canon = canonical_value(payload)
    canon["report_sha256"] = domain_digest(H2A_STAGE2A_REPORT_DOMAIN, canon)
    return canon


def run_h2a_stage2a_empirical(
    *,
    db_path: str | Path = DEFAULT_DEV_SQLITE_PATH,
    horizon_hours: int = H2A_PRIMARY_HORIZON_HOURS,
    resamples: int = DEFAULT_BOOTSTRAP_RESAMPLES,
    seed: int = DEFAULT_BOOTSTRAP_SEED,
    output_json_path: str | Path | None = None,
) -> dict[str, Any]:
    """Run the full H2-A 12h Stage 2A empirical study against read-only DEV_ONLY SQLite."""
    assert_primary_12h_arm_only(horizon_hours)
    loaded = load_dev_only_tapes(db_path=db_path, symbols=DEFAULT_UNIVERSE)
    windows = canonical_partition_windows(purge_embargo_hours=PURGE_EMBARGO_HOURS)
    provenance = {
        "db_path": loaded.db_path,
        "sqlite_open_mode": "mode=ro&immutable=1",
        "store_role": loaded.store_role,
        "store_end_ms": loaded.store_end_ms,
        "holdout_cutoff_iso": HOLDOUT_START_ISO,
        "holdout_reads": loaded.holdout_reads,
        "oi_rows_read": loaded.oi_rows_read,
        "max_observed_available_ms": loaded.max_observed_available_ms,
        "row_counts_by_symbol": {
            sym: dict(counts) for sym, counts in loaded.row_counts_by_symbol.items()
        },
    }
    report = evaluate_h2a_stage2a_from_tapes(
        tapes=loaded.tapes,
        partition_windows=windows,
        horizon_hours=horizon_hours,
        instruments=CANONICAL_INSTRUMENTS,
        base_costs=H2A_STAGE2A_BASE_COSTS,
        resamples=resamples,
        seed=seed,
        provenance=provenance,
    )
    if output_json_path is not None:
        out_path = Path(output_json_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return report


__all__ = [
    "ALL_PARTITION_NAMES",
    "CANONICAL_INSTRUMENTS",
    "DEFAULT_DEV_SQLITE_PATH",
    "DEFAULT_UNIVERSE",
    "DEV_PARTITION_NAME",
    "DSR_INCREMENT",
    "H2A_PRIMARY_HORIZON_HOURS",
    "H2A_STAGE2A_BASE_COSTS",
    "H2A_STAGE2A_REPORT_DOMAIN",
    "H2A_STAGE2A_SCHEMA_VERSION",
    "H2A_STAGE2A_TASK_ID",
    "HOLDOUT_START_ISO",
    "HOLDOUT_START_MS",
    "L2_VERDICT_FAIL",
    "L2_VERDICT_PASS",
    "M_GLOBAL_AFTER",
    "M_GLOBAL_BEFORE",
    "PURGE_EMBARGO_HOURS",
    "WF_PARTITION_NAMES",
    "LoadedDevDataset",
    "assert_dev_only_sqlite_path",
    "assert_primary_12h_arm_only",
    "canonical_partition_windows",
    "compute_cvar_05",
    "compute_dependence_bootstrap",
    "compute_mtm_and_realized_portfolio_risk",
    "compute_top3_concentration",
    "evaluate_h2a_l2_gate",
    "evaluate_h2a_stage2a_from_tapes",
    "load_dev_only_tapes",
    "run_h2a_stage2a_empirical",
    "summarize_r_distribution",
]
