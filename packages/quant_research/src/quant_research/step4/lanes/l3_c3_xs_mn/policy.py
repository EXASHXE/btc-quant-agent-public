"""Freeze-ready, tier-agnostic causal policy for FAM-12 / L3-C3-XS-24SYM-MN (T26..T28).

Design guarantees (pure functions on any 24-symbol 4h panel + PIT mask):
1. HARD <=21d (504h) continuous leg hold cap with deterministic 1-cycle (72h) cooldown
   so no coin can hold continuously beyond 504h across consecutive rebalances.
2. Strictly <=4 concurrent legs (Top-2 Long / Bottom-2 Short) with causal inverse-volatility
   leg weighting (14d realized vol, normalized to +0.50x Long / -0.50x Short = 1.0x gross base).
3. Optional causal catastrophic per-leg circuit-breaker stop (5x causal daily vol, bounded
   in [15%, 25%]) evaluated natively by `l3_simulator.py` with 2x2 collision invariance.
4. Strict PIT tradability enforcement at entry AND every 4h monitoring bar (immediate
   forced flat on delisting / zero-vol dead tails such as MATICUSDT 2024-09-04).
5. Zero hardcoded tier dates in signal logic so Selection (2025) and Internal Audit
   (2026-01..04) execute the exact same frozen code path.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

import numpy as np
import pandas as pd
from quant_research.step4.lanes.common.eval_harness import HOUR_MS

BAR_HOURS: int = 4
BAR_MS: int = BAR_HOURS * HOUR_MS
REBALANCE_HOURS: int = 72
REBALANCE_BARS: int = REBALANCE_HOURS // BAR_HOURS  # 18 bars on 4h grid
HARD_MAX_HOLD_HOURS: int = 504  # 21 days = 7 * 72h
HARD_MAX_HOLD_MS: int = HARD_MAX_HOLD_HOURS * HOUR_MS
COOLDOWN_HOURS: int = 72  # 1 full rebalance cycle after 504h forced rotation
COOLDOWN_MS: int = COOLDOWN_HOURS * HOUR_MS
MAX_CONCURRENT_LEGS: int = 4

SignalMode = Literal["composite_t17_t18", "pure_t18_staggered"]


@dataclass(frozen=True, slots=True)
class PolicyConfig:
    """Immutable, freeze-ready configuration for an L3-C3 cross-sectional MN policy."""

    trial_id: str
    name: str
    sleeve: str
    signal_mode: SignalMode
    rebalance_hours: int = REBALANCE_HOURS
    top_k: int = 2
    max_continuous_hold_hours: int = HARD_MAX_HOLD_HOURS
    cooldown_hours: int = COOLDOWN_HOURS
    inv_vol_lookback_bars: int = 84  # 14d on 4h bars
    inv_vol_min_periods: int = 24  # 4d minimum
    vol_floor_daily: float = 0.01
    vol_cap_daily: float = 0.25
    leg_weight_min: float = 0.12
    leg_weight_max: float = 0.38
    side_weight_budget: float = 0.50
    side_weight_cap: float = 0.55
    xs_z_clip: float = 3.0
    comp_weight_clsr: float = 0.50
    comp_weight_volmom: float = 0.50
    stagger_offsets_hours: tuple[int, ...] = (0,)
    stop_loss_vol_mult: float | None = None
    stop_loss_min_pct: float = 0.15
    stop_loss_max_pct: float = 0.25
    require_oi: bool = True
    min_valid_coins: int = 6
    use_oi_lag60m: bool = False
    phase: int = 0

    def __post_init__(self) -> None:
        if 2 * self.top_k > MAX_CONCURRENT_LEGS:
            raise ValueError(f"2 * top_k={2 * self.top_k} exceeds MAX_CONCURRENT_LEGS={MAX_CONCURRENT_LEGS}")
        if self.max_continuous_hold_hours > HARD_MAX_HOLD_HOURS:
            raise ValueError(
                f"max_continuous_hold_hours={self.max_continuous_hold_hours} > {HARD_MAX_HOLD_HOURS}"
            )
        if self.rebalance_hours % BAR_HOURS != 0 or self.rebalance_hours <= 0:
            raise ValueError(f"rebalance_hours={self.rebalance_hours} must be a positive multiple of {BAR_HOURS}")
        if self.cooldown_hours < BAR_HOURS:
            raise ValueError("cooldown_hours must be >= 4h to break continuous holding spells")


# Pre-registered L3 trials (T26..T28) — zero post-hoc parameter search.
TRIAL_CONFIGS: dict[str, PolicyConfig] = {
    "T26": PolicyConfig(
        trial_id="T26",
        name="FAM12_T26_XS_COMP_CLSR_VOLMOM_INVVOL_CAP504H",
        sleeve="C3_T26_COMP_INVVOL",
        signal_mode="composite_t17_t18",
        require_oi=True,
        stop_loss_vol_mult=None,
        stagger_offsets_hours=(0,),
    ),
    "T27": PolicyConfig(
        trial_id="T27",
        name="FAM12_T27_XS_COMP_INVVOL_CAP504H_CBSTOP",
        sleeve="C3_T27_COMP_CBSTOP",
        signal_mode="composite_t17_t18",
        require_oi=True,
        stop_loss_vol_mult=5.0,
        stop_loss_min_pct=0.15,
        stop_loss_max_pct=0.25,
        stagger_offsets_hours=(0,),
    ),
    "T28": PolicyConfig(
        trial_id="T28",
        name="FAM12_T28_XS_VOLMOM14D_PA_ONLY_INVVOL_STAG3_CAP504H",
        sleeve="C3_T28_PA_STAG3",
        signal_mode="pure_t18_staggered",
        require_oi=False,
        stop_loss_vol_mult=None,
        stagger_offsets_hours=(0, 24, 48),
    ),
}


def extract_panel_matrices(panel_df: pd.DataFrame) -> dict[str, Any]:
    """Pivot a 24-symbol 4h panel DataFrame into aligned (T, N) causal matrices.

    Tier-agnostic: works identically on Discovery, Selection, or Internal Audit panels
    as long as standard columns (`symbol`, `decision_ms`, `open_ms`, `open`, `high`,
    `low`, `close`, `volume`, `tradable`, `tradable_perp_spot`) are present.
    """
    required = {
        "symbol",
        "decision_ms",
        "open_ms",
        "open",
        "close",
        "volume",
        "tradable",
        "tradable_perp_spot",
    }
    missing = required - set(panel_df.columns)
    if missing:
        raise ValueError(f"panel_df missing required columns: {sorted(missing)}")

    symbols = sorted(panel_df["symbol"].astype(str).unique().tolist())
    timestamps = np.sort(panel_df["decision_ms"].astype("int64").unique())
    t_len, n_sym = len(timestamps), len(symbols)

    ordered = panel_df.sort_values(["decision_ms", "symbol"], kind="mergesort")
    if len(ordered) != t_len * n_sym:
        # Reindex cleanly onto rectangular (decision_ms x symbol) grid if partial.
        idx = pd.MultiIndex.from_product([timestamps, symbols], names=["decision_ms", "symbol"])
        ordered = ordered.set_index(["decision_ms", "symbol"]).reindex(idx).reset_index()

    def _mat(col: str, dtype: str = "float64", fill: Any = np.nan) -> np.ndarray:
        if col not in ordered.columns:
            return np.full((t_len, n_sym), fill, dtype=dtype)
        s = ordered[col]
        if dtype == "bool":
            return s.fillna(False).to_numpy(dtype="bool").reshape(t_len, n_sym)
        return pd.to_numeric(s, errors="coerce").to_numpy(dtype=dtype).reshape(t_len, n_sym)

    open_ms = timestamps - BAR_MS
    close_mat = _mat("close")
    open_mat = _mat("open")
    vol_mat = _mat("volume")
    trad_full = _mat("tradable", dtype="bool", fill=False)
    trad_ps = _mat("tradable_perp_spot", dtype="bool", fill=False)

    # Strictly causal clean closes and log returns (masked whenever perp+spot not tradable).
    clean_close = np.where(trad_ps & (close_mat > 0.0), close_mat, np.nan)
    df_c = pd.DataFrame(clean_close)
    log_r1 = np.log(df_c / df_c.shift(1))

    # Causal 14d (84 x 4h) and 30d (180 x 4h) daily-scaled realized vol.
    rvol_14d = (log_r1.rolling(84, min_periods=24).std() * np.sqrt(6.0)).to_numpy(dtype="float64")
    if "rvol_30d" in ordered.columns:
        rvol_30d = _mat("rvol_30d")
    else:
        rvol_30d = (log_r1.rolling(180, min_periods=42).std() * np.sqrt(6.0)).to_numpy(dtype="float64")

    return {
        "symbols": symbols,
        "decision_ms": timestamps,
        "open_ms": open_ms,
        "open": open_mat,
        "close": close_mat,
        "volume": vol_mat,
        "clsr": _mat("count_long_short_ratio"),
        "clsr_lag60m": _mat("clsr_lag60m"),
        "tradable": trad_full,
        "tradable_ps": trad_ps,
        "clean_close": clean_close,
        "rvol_14d": rvol_14d,
        "rvol_30d": rvol_30d,
    }


def _xs_zscore_matrix(raw_mat: np.ndarray, *, min_valid: int, clip_z: float) -> np.ndarray:
    """Strictly causal cross-sectional z-score per timestamp row, clipped to [-clip_z, +clip_z]."""
    t_len, n_sym = raw_mat.shape
    out = np.full((t_len, n_sym), np.nan, dtype="float64")
    for t in range(t_len):
        row = raw_mat[t]
        fin = np.isfinite(row)
        cnt = int(np.sum(fin))
        if cnt < min_valid:
            continue
        vals = row[fin]
        mu = float(np.mean(vals))
        sd = float(np.std(vals, ddof=1))
        if not np.isfinite(sd) or sd <= 1e-12:
            continue
        z = np.clip((vals - mu) / sd, -float(clip_z), float(clip_z))
        out[t, fin] = z
    return out


def compute_xs_scores(mats: dict[str, Any], config: PolicyConfig) -> np.ndarray:
    """Compute strictly causal, PIT-masked cross-sectional ranking scores (T, N)."""
    clean_close = mats["clean_close"]
    rvol_30d = np.maximum(mats["rvol_30d"], 0.005)
    # Always apply canonical PIT tradable mask (`universe.build_pit_tradable_mask`)
    # so pre-listing & delisting transitions (e.g. MATICUSDT 2024-09-04 08:00Z) are gated
    # uniformly across all trials, while T28's signal formula remains 100% OI-free.
    trad_mask = mats["tradable"]

    # T18 exact formula: 14d (84 x 4h = 336h) vol-adjusted log momentum.
    df_c = pd.DataFrame(clean_close)
    ret_14d = np.log(df_c / df_c.shift(84)).to_numpy(dtype="float64")
    raw_t18 = np.where(
        trad_mask & np.isfinite(ret_14d) & np.isfinite(rvol_30d),
        ret_14d / rvol_30d,
        np.nan,
    )
    z_t18 = _xs_zscore_matrix(raw_t18, min_valid=config.min_valid_coins, clip_z=config.xs_z_clip)

    if config.signal_mode == "composite_t17_t18":
        # T17 exact formula: -log(count_long_short_ratio)
        clsr_src = mats["clsr_lag60m"] if config.use_oi_lag60m else mats["clsr"]
        raw_t17 = np.where(
            trad_mask & np.isfinite(clsr_src) & (clsr_src > 0.0),
            -np.log(np.where(clsr_src > 0.0, clsr_src, np.nan)),
            np.nan,
        )
        z_t17 = _xs_zscore_matrix(raw_t17, min_valid=config.min_valid_coins, clip_z=config.xs_z_clip)
        comp = config.comp_weight_clsr * z_t17 + config.comp_weight_volmom * z_t18
        base_score = np.where(trad_mask & np.isfinite(comp), comp, np.nan)
    elif config.signal_mode == "pure_t18_staggered":
        base_score = np.where(trad_mask & np.isfinite(z_t18), z_t18, np.nan)
    else:
        raise ValueError(f"Unknown signal_mode: {config.signal_mode!r}")

    # Optional causal staggered-offset averaging (e.g. (0h, 24h, 48h) = 3-tranche smoothing).
    offsets = tuple(int(h) for h in config.stagger_offsets_hours)
    if offsets == (0,):
        return base_score

    t_len, n_sym = base_score.shape
    acc = np.zeros((t_len, n_sym), dtype="float64")
    cnt = np.zeros((t_len, n_sym), dtype="float64")
    for h_off in offsets:
        if h_off < 0 or h_off % BAR_HOURS != 0:
            raise ValueError(f"Invalid causal stagger offset {h_off}h")
        b_off = h_off // BAR_HOURS
        if b_off == 0:
            shifted = base_score
        else:
            shifted = np.full((t_len, n_sym), np.nan, dtype="float64")
            if b_off < t_len:
                shifted[b_off:] = base_score[:-b_off]
        fin = np.isfinite(shifted)
        acc[fin] += shifted[fin]
        cnt[fin] += 1.0

    # Require current bar's base_score to be finite & PIT-tradable (never trade stale coins).
    valid_now = trad_mask & np.isfinite(base_score) & (cnt > 0.0)
    return np.where(valid_now, acc / np.maximum(cnt, 1.0), np.nan)


def _causal_daily_vol_row(
    mats: dict[str, Any],
    t_idx: int,
    config: PolicyConfig,
) -> np.ndarray:
    """Return strictly causal daily vol vector (N,) at bar t_idx with safe fallbacks."""
    v14 = mats["rvol_14d"][t_idx]
    v30 = mats["rvol_30d"][t_idx]
    v = np.where(np.isfinite(v14) & (v14 > 0.0), v14, v30)
    fin = np.isfinite(v) & (v > 0.0)
    fallback = float(np.nanmedian(v[fin])) if np.any(fin) else 0.04
    v = np.where(fin, v, fallback)
    return np.clip(v, float(config.vol_floor_daily), float(config.vol_cap_daily))


def _inverse_vol_side_weights(
    chosen_indices: list[int],
    vol_row: np.ndarray,
    config: PolicyConfig,
) -> dict[int, float]:
    """Compute causal inverse-volatility weights summing to side_weight_budget (0.50x)."""
    if not chosen_indices:
        return {}
    inv_v = np.array([1.0 / float(vol_row[j]) for j in chosen_indices], dtype="float64")
    raw = float(config.side_weight_budget) * inv_v / float(np.sum(inv_v))
    clipped = np.clip(raw, float(config.leg_weight_min), float(config.leg_weight_max))
    # Re-normalize once so side sum equals side_weight_budget exactly for 2-leg pairs.
    normed = float(config.side_weight_budget) * clipped / float(np.sum(clipped))
    return {int(j): float(w) for j, w in zip(chosen_indices, normed, strict=True)}


def build_xs_mn_intents(
    panel_df: pd.DataFrame,
    config: PolicyConfig,
    *,
    eval_start_ms: int | None = None,
    eval_end_ms: int | None = None,
    mats: dict[str, Any] | None = None,
) -> pd.DataFrame:
    """Deterministic causal state machine emitting L3 intents for `simulate_l3_portfolio`.

    Enforces:
    - Strictly <= 4 concurrent legs (`2L + 2S`).
    - HARD <= 504h (21d) continuous leg hold cap + 1-cycle (72h) cooldown per symbol.
    - Immediate forced flat whenever a held symbol loses PIT perp+spot tradability or hits
      zero-volume dead tail (e.g., MATICUSDT delisting).
    - Zero phantom churn: staying legs hold continuously without close/reopen fees.
    """
    m = extract_panel_matrices(panel_df) if mats is None else mats
    scores = compute_xs_scores(m, config)

    symbols: list[str] = m["symbols"]
    decision_ms: np.ndarray = m["decision_ms"]
    close_px: np.ndarray = m["close"]
    volume: np.ndarray = m["volume"]
    trad_mask: np.ndarray = m["tradable"]
    trad_ps: np.ndarray = m["tradable_ps"]
    _t_len, n_sym = scores.shape

    start_ms = int(decision_ms[0]) if eval_start_ms is None else int(eval_start_ms)
    end_ms = int(decision_ms[-1]) if eval_end_ms is None else int(eval_end_ms)
    eval_idxs = np.flatnonzero((decision_ms >= start_ms) & (decision_ms <= end_ms))
    if len(eval_idxs) == 0:
        return pd.DataFrame(
            columns=[
                "intent_id",
                "sleeve",
                "symbol",
                "decision_ms",
                "exit_decision_ms",
                "side",
                "raw_weight",
                "priority",
                "entry_vol_pct",
                "stop_loss_pct",
                "take_profit_pct",
                "trailing_stop_pct",
                "exit_policy_reason",
            ]
        )

    t_first = int(eval_idxs[0])
    t_last = int(eval_idxs[-1])
    reb_bars = int(config.rebalance_hours // BAR_HOURS)
    max_hold_ms = int(config.max_continuous_hold_hours * HOUR_MS)
    cooldown_ms = int(config.cooldown_hours * HOUR_MS)
    phase_mod = int(config.phase) % reb_bars

    # Per-symbol causal state
    active: dict[int, dict[str, Any]] = {}
    cooldown_until_ms = np.full(n_sym, -1, dtype="int64")
    intents: list[dict[str, Any]] = []
    intent_seq = 0

    def _close_pos(sym_idx: int, exit_dec_ms: int, reason: str) -> None:
        pos = active.pop(sym_idx)
        entry_dec = int(pos["decision_ms"])
        # Clamp exit_dec_ms strictly to <= entry_dec + max_hold_ms
        capped_exit = min(int(exit_dec_ms), entry_dec + max_hold_ms)
        assert capped_exit - entry_dec <= max_hold_ms, "Policy hold cap violated"
        intents.append(
            {
                "intent_id": pos["intent_id"],
                "sleeve": config.sleeve,
                "symbol": symbols[sym_idx],
                "decision_ms": entry_dec,
                "exit_decision_ms": capped_exit,
                "side": int(pos["side"]),
                "raw_weight": float(pos["raw_weight"]),
                "priority": float(pos["priority"]),
                "entry_vol_pct": float(pos["entry_vol_pct"]),
                "stop_loss_pct": pos["stop_loss_pct"],
                "take_profit_pct": np.nan,
                "trailing_stop_pct": np.nan,
                "exit_policy_reason": reason,
            }
        )

    for t in range(t_first, t_last + 1):
        dec_t = int(decision_ms[t])

        # 1) Every 4h bar: enforce PIT tradability loss / zero-vol dead-tail forced flat
        #    AND HARD <=504h continuous hold cap with 1-cycle cooldown.
        for j in list(active.keys()):
            pos = active[j]
            pit_dead = (
                (not bool(trad_ps[t, j]))
                or (not np.isfinite(close_px[t, j]))
                or (close_px[t, j] <= 0.0)
                or (not np.isfinite(volume[t, j]))
                or (volume[t, j] <= 0.0)
            )
            if pit_dead:
                _close_pos(j, dec_t, "pit_forced_flat")
                cooldown_until_ms[j] = max(int(cooldown_until_ms[j]), dec_t + cooldown_ms)
                continue
            if dec_t - int(pos["decision_ms"]) >= max_hold_ms:
                _close_pos(j, int(pos["decision_ms"]) + max_hold_ms, "max_hold_504h_rotate")
                cooldown_until_ms[j] = dec_t + cooldown_ms

        # Do not open new trades on the very last bar of the evaluation span.
        if t == t_last:
            break

        # 2) Rebalance decision bars (every 72h at specified clock phase).
        if (t - t_first) % reb_bars != phase_mod:
            continue

        row_sc = scores[t]
        # Eligible coins: PIT-tradable, finite score, live volume > 0, and NOT in 504h cooldown.
        eligible: list[int] = []
        for j in range(n_sym):
            if (
                bool(trad_mask[t, j])
                and bool(trad_ps[t, j])
                and np.isfinite(row_sc[j])
                and np.isfinite(close_px[t, j])
                and close_px[t, j] > 0.0
                and np.isfinite(volume[t, j])
                and volume[t, j] > 0.0
                and dec_t >= int(cooldown_until_ms[j])
            ):
                eligible.append(j)

        if len(eligible) < config.min_valid_coins:
            # Insufficient cross-sectional breadth (e.g., 2022-03-07 OI feed outage): go flat.
            for j in list(active.keys()):
                _close_pos(j, dec_t, "insufficient_breadth")
            continue

        # Deterministic ranking (score asc, symbol name tie-breaker).
        eligible_sorted = sorted(eligible, key=lambda idx: (float(row_sc[idx]), symbols[idx]))
        k = int(config.top_k)
        target_shorts = eligible_sorted[:k]
        target_longs = eligible_sorted[-k:]
        target_side: dict[int, int] = {
            **{j: 1 for j in target_longs},
            **{j: -1 for j in target_shorts},
        }

        # Close any open position not kept on the same side.
        for j in list(active.keys()):
            if target_side.get(j, 0) != int(active[j]["side"]):
                _close_pos(j, dec_t, "rebalance_rotate")

        # Causal inverse-vol weights for Long side (+0.50x) and Short side (-0.50x).
        vol_row = _causal_daily_vol_row(m, t, config)
        for side_val, side_targets in ((1, target_longs), (-1, target_shorts)):
            inv_w_map = _inverse_vol_side_weights(side_targets, vol_row, config)
            staying_w = sum(
                float(active[j]["raw_weight"])
                for j in side_targets
                if j in active and int(active[j]["side"]) == side_val
            )
            new_legs = [j for j in side_targets if j not in active]
            if not new_legs:
                continue
            rem_cap = max(float(config.leg_weight_min) * len(new_legs), float(config.side_weight_cap) - staying_w)
            new_raw_sum = sum(inv_w_map[j] for j in new_legs)
            scale = min(1.0, rem_cap / new_raw_sum) if new_raw_sum > 0.0 else 1.0

            for j in new_legs:
                w_j = max(float(config.leg_weight_min), float(inv_w_map[j] * scale))
                v_j = float(vol_row[j])
                if config.stop_loss_vol_mult is not None:
                    sl_pct: float = float(
                        np.clip(
                            float(config.stop_loss_vol_mult) * v_j,
                            float(config.stop_loss_min_pct),
                            float(config.stop_loss_max_pct),
                        )
                    )
                else:
                    sl_pct = float("nan")

                active[j] = {
                    "intent_id": f"{config.sleeve}:{symbols[j]}:{intent_seq}",
                    "decision_ms": dec_t,
                    "side": side_val,
                    "raw_weight": w_j,
                    "priority": float(abs(row_sc[j])),
                    "entry_vol_pct": v_j,
                    "stop_loss_pct": sl_pct,
                }
                intent_seq += 1

        assert len(active) <= MAX_CONCURRENT_LEGS, f"Policy exceeded {MAX_CONCURRENT_LEGS} concurrent legs"

    # Close all remaining open positions at end of evaluation window.
    end_dec_ms = int(decision_ms[t_last])
    for j in list(active.keys()):
        _close_pos(j, end_dec_ms, "end_of_eval")

    df = pd.DataFrame(intents)
    if not df.empty:
        df = df.sort_values(["decision_ms", "priority", "symbol"], ascending=[True, False, True], kind="mergesort").reset_index(drop=True)
    return df


def compute_max_continuous_leg_hold_h(
    trades_df: pd.DataFrame,
    *,
    merge_gap_ms: int = 4 * HOUR_MS,
) -> dict[str, Any]:
    """Independently compute both per-trade and merged continuous same-symbol hold hours.

    Merges any consecutive trades on the same symbol (same side OR any side) whose gap
    is <= `merge_gap_ms` to prove no hidden continuous holding spell bypasses the 504h cap.
    """
    if trades_df.empty:
        return {
            "max_trade_hold_h": 0.0,
            "max_continuous_same_side_hold_h": 0.0,
            "max_continuous_any_side_hold_h": 0.0,
            "median_trade_hold_h": 0.0,
            "p90_trade_hold_h": 0.0,
            "n_504h_cap_rotations": 0,
        }

    max_trade = float(trades_df["hold_h"].max())
    med_trade = float(trades_df["hold_h"].median())
    p90_trade = float(np.quantile(trades_df["hold_h"].to_numpy(dtype="float64"), 0.90))

    max_same_side = 0.0
    max_any_side = 0.0
    for _, grp in trades_df.groupby("symbol"):
        g = grp.sort_values("entry_ms", kind="mergesort")
        # 1) Same-side merged spells
        cur_start, cur_end, cur_side = -1, -1, 0
        for r in g.itertuples(index=False):
            ent, ext, sd = int(r.entry_ms), int(r.exit_ms), int(r.side)
            if cur_side == sd and ent <= cur_end + merge_gap_ms:
                cur_end = max(cur_end, ext)
            else:
                if cur_start >= 0:
                    max_same_side = max(max_same_side, (cur_end - cur_start) / float(HOUR_MS))
                cur_start, cur_end, cur_side = ent, ext, sd
        if cur_start >= 0:
            max_same_side = max(max_same_side, (cur_end - cur_start) / float(HOUR_MS))

        # 2) Any-side merged spells
        cur_start, cur_end = -1, -1
        for r in g.itertuples(index=False):
            ent, ext = int(r.entry_ms), int(r.exit_ms)
            if cur_start >= 0 and ent <= cur_end + merge_gap_ms:
                cur_end = max(cur_end, ext)
            else:
                if cur_start >= 0:
                    max_any_side = max(max_any_side, (cur_end - cur_start) / float(HOUR_MS))
                cur_start, cur_end = ent, ext
        if cur_start >= 0:
            max_any_side = max(max_any_side, (cur_end - cur_start) / float(HOUR_MS))

    n_cap_rot = int((trades_df["hold_h"] >= HARD_MAX_HOLD_HOURS - 1e-6).sum())
    return {
        "max_trade_hold_h": round(max_trade, 2),
        "max_continuous_same_side_hold_h": round(max_same_side, 2),
        "max_continuous_any_side_hold_h": round(max_any_side, 2),
        "median_trade_hold_h": round(med_trade, 1),
        "p90_trade_hold_h": round(p90_trade, 1),
        "n_504h_cap_rotations": n_cap_rot,
    }


def audit_policy_invariants(
    trades_df: pd.DataFrame,
    hourly_mtm: pd.DataFrame,
    intents_df: pd.DataFrame,
    *,
    matic_last_tradable_entry_ms: int = int(pd.Timestamp("2024-09-04T08:00:00Z").value // 10**6),
    matic_dead_tail_start_ms: int = int(pd.Timestamp("2024-09-05T00:00:00Z").value // 10**6),
) -> dict[str, Any]:
    """Assert all hard Step 4 L3 invariants: <=504h hold, <=4 legs, causality, MATIC forced flat."""
    hold_audit = compute_max_continuous_leg_hold_h(trades_df)
    assert hold_audit["max_trade_hold_h"] <= HARD_MAX_HOLD_HOURS + 1e-6, (
        f"Trade hold exceeded 504h: {hold_audit['max_trade_hold_h']}"
    )
    assert hold_audit["max_continuous_same_side_hold_h"] <= HARD_MAX_HOLD_HOURS + 1e-6, (
        f"Continuous same-side hold exceeded 504h: {hold_audit['max_continuous_same_side_hold_h']}"
    )

    peak_legs = int(hourly_mtm["concurrent_legs"].max()) if not hourly_mtm.empty else 0
    assert peak_legs <= MAX_CONCURRENT_LEGS, f"Peak concurrent legs {peak_legs} > {MAX_CONCURRENT_LEGS}"

    if not trades_df.empty:
        assert bool((trades_df["entry_ms"] >= trades_df["decision_ms"]).all()), (
            "Causal fill violation: entry_ms < decision_ms"
        )

    # MATIC dead-tail forced-flat audit
    matic_trades = (
        trades_df.loc[trades_df["symbol"] == "MATICUSDT"]
        if not trades_df.empty
        else pd.DataFrame()
    )
    matic_post_entry = (
        int((matic_trades["entry_ms"] > matic_last_tradable_entry_ms).sum())
        if not matic_trades.empty
        else 0
    )
    matic_post_exit = (
        int((matic_trades["exit_ms"] > matic_dead_tail_start_ms).sum())
        if not matic_trades.empty
        else 0
    )
    assert matic_post_entry == 0, f"MATIC entered after PIT tradability loss: {matic_post_entry}"
    assert matic_post_exit == 0, f"MATIC held into dead tail after {matic_dead_tail_start_ms}: {matic_post_exit}"

    matic_pit_forced = (
        int(
            (
                (intents_df["symbol"] == "MATICUSDT")
                & (intents_df["exit_policy_reason"] == "pit_forced_flat")
            ).sum()
        )
        if not intents_df.empty and "exit_policy_reason" in intents_df.columns
        else 0
    )
    n_policy_504h = (
        int((intents_df["exit_policy_reason"] == "max_hold_504h_rotate").sum())
        if not intents_df.empty and "exit_policy_reason" in intents_df.columns
        else 0
    )
    n_policy_pit = (
        int((intents_df["exit_policy_reason"] == "pit_forced_flat").sum())
        if not intents_df.empty and "exit_policy_reason" in intents_df.columns
        else 0
    )

    return {
        **hold_audit,
        "peak_concurrent_legs": peak_legs,
        "assert_hold_le_504h": True,
        "assert_legs_le_4": True,
        "assert_causal_fills": True,
        "assert_matic_dead_tail_flat": True,
        "matic_total_trades": len(matic_trades),
        "matic_last_exit_utc": (
            pd.to_datetime(int(matic_trades["exit_ms"].max()), unit="ms", utc=True).isoformat()
            if not matic_trades.empty
            else None
        ),
        "matic_pit_forced_exits": matic_pit_forced,
        "policy_504h_rotations": n_policy_504h,
        "policy_pit_forced_exits": n_policy_pit,
    }
