"""L2 FundingLedger and V2 schema-bound FundingLedgerV2 with audited cadence transition rules."""

from __future__ import annotations

import hashlib
import json
import math
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any, Literal

import numpy as np
import pandas as pd

from ....dev_loader import (
    CANONICAL_SCHEMA_BINDINGS,
    DEV_CUTOFF_MS,
    DatasetSchemaBinding,
    HoldoutBoundaryError,
    SchemaBindingError,
    verify_dataframe_schema,
)
from .asof import assert_causal_alignment
from .constants import (
    ASOF_MARK_PROXY_LABEL,
    FIVE_MIN_MS,
    HOUR_MS,
    V2_BOUNDARY_SENSITIVITY_MS,
    V2_DEFAULT_JITTER_TOL_MS,
    V2_MAX_FUNDING_MARK_AGE_MS,
    _assert_strict_lt_wall_array,
)


def build_funding_ledger(
    funding_df: pd.DataFrame,
    mark_klines_df: pd.DataFrame,
    *,
    funding_time_col: str = "funding_time_ms",
    funding_rate_col: str = "funding_rate",
    interval_col: str = "interval_hours",
    mark_time_col: str = "open_ms",
    mark_avail_col: str = "available_ms",
    mark_price_col: str = "close",
    max_mark_stale_ms: int = 600_000,
    strict_mark_match: bool = False,
) -> pd.DataFrame:
    """Build exact funding ledger by causally joining mark_klines (ignores funding.mark_price).

    Handles variable settlement cadence (e.g., SOL 2h/4h/8h) and +1ms funding_time_ms jitter.
    """
    cols_out = [
        "funding_time_ms",
        "funding_rate",
        "interval_hours",
        "mark_price",
        "mark_available_ms",
        "mark_age_ms",
        "mark_stale",
    ]
    if funding_df.empty:
        return pd.DataFrame(columns=cols_out)

    f = funding_df.copy()
    if funding_time_col not in f.columns or funding_rate_col not in f.columns:
        raise ValueError(
            f"funding_df requires '{funding_time_col}' and '{funding_rate_col}'"
        )
    f["funding_time_ms"] = pd.to_numeric(f[funding_time_col], errors="raise").astype("int64")
    f["funding_rate"] = pd.to_numeric(f[funding_rate_col], errors="raise").astype("float64")
    f = (
        f.sort_values("funding_time_ms", kind="mergesort")
        .drop_duplicates(subset=["funding_time_ms"], keep="last")
        .reset_index(drop=True)
    )

    # Infer missing interval_hours from consecutive settlement timestamps (handles 2/4/8h shifts).
    inferred_h = f["funding_time_ms"].diff().div(HOUR_MS).round()
    if interval_col in f.columns:
        raw_iv = pd.to_numeric(f[interval_col], errors="coerce")
        f["interval_hours"] = raw_iv.where(raw_iv.notna() & (raw_iv > 0), inferred_h)
    else:
        f["interval_hours"] = inferred_h

    if mark_klines_df.empty:
        if strict_mark_match:
            raise ValueError("mark_klines_df is empty; cannot populate funding mark_price")
        f["mark_price"] = np.nan
        f["mark_available_ms"] = np.nan
        f["mark_age_ms"] = np.nan
        f["mark_stale"] = True
        return f[cols_out]

    m = mark_klines_df.copy()
    if mark_price_col not in m.columns:
        raise ValueError(f"mark_klines_df missing '{mark_price_col}'")
    if mark_avail_col in m.columns:
        m["mark_available_ms"] = pd.to_numeric(m[mark_avail_col], errors="raise").astype("int64")
    elif "close_ms" in m.columns:
        m["mark_available_ms"] = pd.to_numeric(m["close_ms"], errors="raise").astype("int64")
    elif mark_time_col in m.columns:
        m["mark_available_ms"] = pd.to_numeric(m[mark_time_col], errors="raise").astype("int64")
    else:
        raise ValueError(
            f"mark_klines_df requires '{mark_avail_col}', 'close_ms', or '{mark_time_col}'"
        )

    m["mark_price"] = pd.to_numeric(m[mark_price_col], errors="raise").astype("float64")
    m = (
        m[["mark_available_ms", "mark_price"]]
        .dropna(subset=["mark_price"])
        .sort_values("mark_available_ms", kind="mergesort")
        .drop_duplicates(subset=["mark_available_ms"], keep="last")
        .reset_index(drop=True)
    )

    joined = pd.merge_asof(
        f[["funding_time_ms", "funding_rate", "interval_hours"]],
        m,
        left_on="funding_time_ms",
        right_on="mark_available_ms",
        direction="backward",
    )
    assert_causal_alignment(
        joined["mark_available_ms"],
        joined["funding_time_ms"],
        label="funding_mark_kline",
        allow_null_feature=not strict_mark_match,
    )
    joined["mark_age_ms"] = joined["funding_time_ms"] - joined["mark_available_ms"]
    joined["mark_stale"] = joined["mark_available_ms"].isna() | (
        joined["mark_age_ms"] > max_mark_stale_ms
    )
    if strict_mark_match and joined["mark_stale"].any():
        bad = int(joined["mark_stale"].sum())
        raise ValueError(f"Funding ledger has {bad} stale/unmatched mark_price rows")
    return joined[cols_out].reset_index(drop=True)


class FundingLedger:
    """Pre-indexed funding ledger for O(log N) per-trade cashflow calculation."""

    def __init__(self, ledger_df: pd.DataFrame) -> None:
        if ledger_df.empty:
            self.times = np.empty(0, dtype="int64")
            self.rates = np.empty(0, dtype="float64")
            self.marks = np.empty(0, dtype="float64")
            self.df = ledger_df.copy()
            return
        ordered = ledger_df.sort_values("funding_time_ms", kind="mergesort").reset_index(drop=True)
        self.df = ordered
        self.times = ordered["funding_time_ms"].to_numpy(dtype="int64")
        self.rates = ordered["funding_rate"].to_numpy(dtype="float64")
        if "mark_price" in ordered.columns:
            self.marks = pd.to_numeric(ordered["mark_price"], errors="coerce").to_numpy(
                dtype="float64"
            )
        else:
            self.marks = np.full(len(ordered), np.nan, dtype="float64")

    @classmethod
    def from_frames(
        cls,
        funding_df: pd.DataFrame,
        mark_klines_df: pd.DataFrame,
        **kwargs: Any,
    ) -> FundingLedger:
        return cls(build_funding_ledger(funding_df, mark_klines_df, **kwargs))

    def cashflow(
        self,
        *,
        side: int,
        entry_ms: int,
        exit_ms: int,
        entry_price: float,
        adverse_funding_mult: float = 1.0,
    ) -> tuple[float, int, float]:
        """Compute settled funding cashflow over (entry_ms, exit_ms] per 1.0x entry notional.

        Sign convention:
        - side = +1 (long), funding_rate > 0  => negative cashflow (long pays)
        - side = -1 (short), funding_rate > 0 => positive cashflow (short receives)
        - adverse_funding_mult > 1.0 amplifies ONLY funding payments (cashflow < 0).

        Returns (funding_pct, n_settlements, sum_signed_rate).
        """
        if len(self.times) == 0 or exit_ms <= entry_ms or entry_price <= 0.0:
            return 0.0, 0, 0.0
        lo = int(np.searchsorted(self.times, int(entry_ms), side="right"))
        hi = int(np.searchsorted(self.times, int(exit_ms), side="right"))
        if lo >= hi:
            return 0.0, 0, 0.0
        rates = self.rates[lo:hi]
        marks = self.marks[lo:hi]
        # Constant-quantity contract (Q = N / entry_price): notional at settlement = Q * mark.
        mark_ratio = np.where(np.isfinite(marks) & (marks > 0.0), marks / float(entry_price), 1.0)
        cf = -float(side) * mark_ratio * rates
        if adverse_funding_mult != 1.0:
            cf = np.where(cf < 0.0, cf * float(adverse_funding_mult), cf)
        return float(np.sum(cf)), int(hi - lo), float(np.sum(-float(side) * rates))


@dataclass(frozen=True, slots=True)
class FundingCoverageSpec:
    """Explicit completeness metadata distinguishing evidenced empty intervals from missing feeds."""

    symbol: str
    coverage_start_ms: int
    coverage_end_ms: int
    coverage_status: Literal["EVIDENCED_COMPLETE", "EVIDENCED_EMPTY", "UNKNOWN"]
    expected_cadence_hours: int | None = None
    jitter_tolerance_ms: int = V2_DEFAULT_JITTER_TOL_MS
    source_hash: str = ""

    def __post_init__(self) -> None:
        if int(self.coverage_start_ms) >= DEV_CUTOFF_MS:
            raise HoldoutBoundaryError(
                f"FundingCoverageSpec coverage_start_ms={self.coverage_start_ms} >= W"
            )
        if int(self.coverage_end_ms) > DEV_CUTOFF_MS:
            raise HoldoutBoundaryError(
                f"FundingCoverageSpec coverage_end_ms={self.coverage_end_ms} > W"
            )
        if int(self.coverage_start_ms) >= int(self.coverage_end_ms):
            raise ValueError("FundingCoverageSpec requires coverage_start_ms < coverage_end_ms")


@dataclass(frozen=True, slots=True)
class FundingAuditSummary:
    """Schema binding, coverage, cadence, and mark-join diagnostics for FundingLedgerV2."""

    symbol: str
    funding_binding_digest: str
    mark_binding_digest: str
    mark_price_status: str
    feature_release_verified: bool
    feature_disabled_reason: str | None
    coverage_status: str
    n_events: int
    duplicate_times: tuple[int, ...]
    conflicting_duplicate_times: tuple[int, ...]
    cadence_gap_intervals: tuple[tuple[int, int, int, int], ...]
    stale_or_missing_mark_times: tuple[int, ...]
    observed_cadence_hours: tuple[int, ...]
    max_mark_age_ms: int | None


class FundingLedgerV2:
    """V2 schema-bound, cadence-verified funding ledger using ASOF_MARK_PROXY.

    Invariants:
    - Never uses funding.mark_price (100% null in archive) or infers rates from mark_klines.
    - Never silently zeros missing funding events, unknown coverage, conflicting duplicates,
      or missing/stale mark bars (age > 300_000 ms or future mark_end_ms / mark_available_ms).
    - Cashflow = -signed_pre_fill_units * multiplier * asof_mark_close * signed_rate on (entry, exit].
    - Keeps settlement economics strictly separate from policy-visible feature publication.
    """

    def __init__(
        self,
        ledger_df: pd.DataFrame,
        *,
        symbol: str,
        coverage_spec: FundingCoverageSpec | None,
        audit: FundingAuditSummary,
    ) -> None:
        self.symbol = str(symbol)
        self.coverage_spec = coverage_spec
        self.audit = audit
        self.df = ledger_df.copy().reset_index(drop=True)
        self._events_cache: tuple[dict[str, Any], ...] | None = None
        if self.df.empty:
            self.times = np.empty(0, dtype="int64")
            self.rates = np.empty(0, dtype="float64")
            self.marks = np.empty(0, dtype="float64")
            self.mark_valid = np.empty(0, dtype=bool)
            self.event_ids: tuple[str, ...] = ()
            self._events_cache = ()
            self._times_list: list[int] = []
            self._interval_hours: tuple[int, ...] = ()
            self._invalid_mark_times: tuple[int, ...] = ()
            self._times_sorted = True
        else:
            self.times = self.df["funding_time_ms"].to_numpy(dtype="int64")
            self.rates = self.df["funding_rate"].to_numpy(dtype="float64")
            self.marks = self.df["mark_price"].to_numpy(dtype="float64")
            self.mark_valid = self.df["mark_valid"].to_numpy(dtype=bool)
            self.event_ids = tuple(self.df["event_id"].astype(str).tolist())
            self._times_list = self.times.tolist()
            self._interval_hours = tuple(
                int(x) for x in self.df["interval_hours"].to_numpy(dtype="int64").tolist()
            )
            self._invalid_mark_times = tuple(
                t for t, ok in zip(self._times_list, self.mark_valid.tolist(), strict=True) if not ok
            )
            self._times_sorted = all(
                self._times_list[k] <= self._times_list[k + 1]
                for k in range(len(self._times_list) - 1)
            )

        self._cov_ref = coverage_spec
        self._gap_pairs: frozenset[tuple[int, int]] = frozenset(
            (int(g[0]), int(g[1])) for g in self.audit.cadence_gap_intervals
        )
        if self.df.empty:
            self._rates_mv = None
            self._marks_mv = None
            self._mark_valid_mv = None
            self._mark_end_mv = None
            self._mark_avail_mv = None
            self._mark_age_mv = None
            self._feat_rel_mv = None
            self._mark_source_col: tuple[str, ...] = ()
            self._mark_status_col: tuple[str, ...] = ()
        else:
            self._rates_mv = memoryview(np.ascontiguousarray(self.rates, dtype="float64"))
            self._marks_mv = memoryview(np.ascontiguousarray(self.marks, dtype="float64"))
            self._mark_valid_mv = memoryview(np.ascontiguousarray(self.mark_valid, dtype=bool))
            self._mark_end_mv = memoryview(
                np.ascontiguousarray(self.df["mark_end_ms"].to_numpy(dtype="float64"))
            )
            self._mark_avail_mv = memoryview(
                np.ascontiguousarray(self.df["mark_available_ms"].to_numpy(dtype="float64"))
            )
            self._mark_age_mv = memoryview(
                np.ascontiguousarray(self.df["mark_age_ms"].to_numpy(dtype="float64"))
            )
            self._feat_rel_mv = memoryview(
                np.ascontiguousarray(self.df["feature_release_ms"].to_numpy(dtype="float64"))
            )
            self._mark_source_col = tuple(self.df["mark_source"].astype(str).tolist())
            self._mark_status_col = tuple(self.df["mark_status"].astype(str).tolist())
        n_ev = len(self._times_list)
        allowed_iv = list(self._interval_hours)
        if (
            coverage_spec is not None
            and coverage_spec.coverage_status == "EVIDENCED_COMPLETE"
            and n_ev > 1
        ):
            cov_end = int(coverage_spec.coverage_end_ms)
            tol = int(coverage_spec.jitter_tolerance_ms)
            gap_pairs = self._gap_pairs
            t_list = self._times_list
            ivs = self._interval_hours
            for k in range(n_ev - 1):
                last_t = t_list[k]
                last_iv_h = ivs[k]
                next_t = t_list[k + 1]
                next_iv_h = ivs[k + 1]
                if (
                    next_iv_h > last_iv_h
                    and next_t <= cov_end
                    and abs((next_t - last_t) - next_iv_h * HOUR_MS) <= tol
                    and (last_t, next_t) not in gap_pairs
                ):
                    allowed_iv[k] = next_iv_h
        self._allowed_iv_h: tuple[int, ...] = tuple(allowed_iv)

        all_valid = False
        self._cov_start = 0
        self._cov_end = 0
        if (
            coverage_spec is not None
            and coverage_spec.coverage_status == "EVIDENCED_COMPLETE"
            and str(coverage_spec.symbol) == self.symbol
            and n_ev > 0
            and self._times_sorted
            and not self.audit.conflicting_duplicate_times
            and not self.audit.duplicate_times
            and not self.audit.cadence_gap_intervals
        ):
            cov_start = int(coverage_spec.coverage_start_ms)
            cov_end = int(coverage_spec.coverage_end_ms)
            tol = int(coverage_spec.jitter_tolerance_ms)
            t_list = self._times_list
            if (t_list[0] - cov_start) <= (self._interval_hours[0] * HOUR_MS + tol):
                ok_steps = True
                a_ivs = self._allowed_iv_h
                for k in range(n_ev - 1):
                    if (t_list[k + 1] - 1 - t_list[k]) > (a_ivs[k] * HOUR_MS + tol):
                        ok_steps = False
                        break
                if ok_steps and (cov_end - t_list[-1]) <= (a_ivs[-1] * HOUR_MS + tol):
                    clean_start = (
                        max(cov_start, self._invalid_mark_times[-1])
                        if self._invalid_mark_times
                        else cov_start
                    )
                    if clean_start <= cov_end:
                        all_valid = True
                        self._cov_start = clean_start
                        self._cov_end = cov_end
        self._all_covered_intervals_valid = all_valid

    @property
    def _events(self) -> tuple[dict[str, Any], ...]:
        cached = self._events_cache
        if cached is None:
            if self.df.empty:
                cached = ()
            else:
                cols = list(self.df.columns)
                col_lists = [self.df[c].tolist() for c in cols]
                cached = tuple(
                    dict(zip(cols, vals, strict=True))
                    for vals in zip(*col_lists, strict=True)
                )
            self._events_cache = cached
        return cached

    @classmethod
    def from_frames(
        cls,
        funding_df: pd.DataFrame,
        mark_klines_df: pd.DataFrame,
        *,
        symbol: str,
        coverage_spec: FundingCoverageSpec | None = None,
        **kwargs: Any,
    ) -> FundingLedgerV2:
        return build_funding_ledger_v2(
            funding_df,
            mark_klines_df,
            symbol=symbol,
            coverage_spec=coverage_spec,
            **kwargs,
        )

    def ledger_digest(self) -> str:
        payload = {
            "symbol": self.symbol,
            "audit": asdict(self.audit),
            "coverage": asdict(self.coverage_spec) if self.coverage_spec is not None else None,
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def visible_funding_features(self, decision_ms: int) -> pd.DataFrame:
        """Return policy-visible funding features strictly <= decision_ms, or empty if unverified."""
        if int(decision_ms) >= DEV_CUTOFF_MS:
            raise HoldoutBoundaryError(
                f"decision_ms={decision_ms} >= DEV_CUTOFF_MS={DEV_CUTOFF_MS}"
            )
        if not self.audit.feature_release_verified or self.df.empty:
            return pd.DataFrame(columns=list(self.df.columns))
        mask = self.df["feature_release_ms"].notna() & (
            self.df["feature_release_ms"] <= int(decision_ms)
        )
        return self.df.loc[mask].copy().reset_index(drop=True)

    def validate_exposure_interval(
        self, start_ms: int, end_ms: int
    ) -> tuple[bool, tuple[str, ...]]:
        """Validate completeness, uniqueness, cadence, and marks for exposed interval (start, end]."""
        s_ms, e_ms = int(start_ms), int(end_ms)
        if s_ms >= DEV_CUTOFF_MS or e_ms >= DEV_CUTOFF_MS:
            raise HoldoutBoundaryError(
                f"Exposure interval ({s_ms}, {e_ms}] violates strict < W={DEV_CUTOFF_MS}"
            )
        if e_ms <= s_ms:
            return True, ()

        cov = self.coverage_spec
        if (
            self._all_covered_intervals_valid
            and cov is self._cov_ref
            and self._cov_start <= s_ms
            and e_ms <= self._cov_end
        ):
            return True, ()

        reasons: list[str] = []
        t_list = self._times_list
        n_ev = len(t_list)
        if cov is None or cov.coverage_status == "UNKNOWN":
            reasons.append("unknown_funding_coverage")
        else:
            if str(cov.symbol) != self.symbol:
                reasons.append(f"funding_coverage_symbol_mismatch:{cov.symbol}!={self.symbol}")
            if s_ms < cov.coverage_start_ms or e_ms > cov.coverage_end_ms:
                reasons.append("exposure_outside_funding_coverage")
            if cov.coverage_status == "EVIDENCED_COMPLETE" and n_ev == 0:
                cadence_ms = int(cov.expected_cadence_hours or 8) * HOUR_MS
                if (e_ms - s_ms) > cadence_ms + cov.jitter_tolerance_ms:
                    reasons.append("missing_funding_events_in_complete_coverage")

        if self.audit.conflicting_duplicate_times:
            for dup_t in self.audit.conflicting_duplicate_times:
                if s_ms < dup_t <= e_ms:
                    reasons.append(f"conflicting_duplicate_funding_event:{dup_t}")
        if self.audit.duplicate_times:
            conflicting = self.audit.conflicting_duplicate_times
            for dup_t in self.audit.duplicate_times:
                if s_ms < dup_t <= e_ms and dup_t not in conflicting:
                    reasons.append(f"duplicate_funding_event:{dup_t}")

        if self.audit.cadence_gap_intervals:
            for g_prev, g_next, _exp_ms, _act_ms in self.audit.cadence_gap_intervals:
                # Missing settlement occurred strictly inside (g_prev, g_next).
                if g_prev < e_ms and g_next > s_ms:
                    reasons.append(f"missing_funding_cadence_gap:{g_prev}..{g_next}")

        lo = bisect_right(t_list, s_ms)
        hi = bisect_right(t_list, e_ms)
        if cov is not None and cov.coverage_status == "EVIDENCED_COMPLETE" and n_ev > 0:
            tol = cov.jitter_tolerance_ms
            ivs = self._interval_hours
            # Check leading gap before the first event in (s_ms, e_ms] and trailing gap after last.
            if lo < hi and lo == 0:
                first_t = t_list[0]
                first_iv_h = ivs[0]
                if (first_t - s_ms) > (first_iv_h * HOUR_MS + tol):
                    reasons.append(f"missing_funding_before:{first_t}")
            if hi > 0:
                last_t = t_list[hi - 1]
                if cov is self._cov_ref:
                    allowed_iv_h = self._allowed_iv_h[hi - 1]
                else:
                    last_iv_h = ivs[hi - 1]
                    allowed_iv_h = last_iv_h
                    if hi < n_ev:
                        next_t = t_list[hi]
                        next_iv_h = ivs[hi]
                        next_dt = next_t - last_t
                        if (
                            next_iv_h > last_iv_h
                            and next_t <= cov.coverage_end_ms
                            and abs(next_dt - next_iv_h * HOUR_MS) <= tol
                            and (last_t, next_t) not in self._gap_pairs
                        ):
                            allowed_iv_h = next_iv_h
                if (e_ms - last_t) > (allowed_iv_h * HOUR_MS + tol):
                    reasons.append(f"missing_funding_after:{last_t}")
            else:
                first_t = t_list[0]
                first_iv_h = ivs[0]
                if (e_ms - s_ms) > (first_iv_h * HOUR_MS + tol) and e_ms < first_t:
                    reasons.append(f"missing_funding_before:{first_t}")

        if self._invalid_mark_times:
            if self._times_sorted:
                inv_lo = bisect_right(self._invalid_mark_times, s_ms)
                inv_hi = bisect_right(self._invalid_mark_times, e_ms)
                for inv_t in self._invalid_mark_times[inv_lo:inv_hi]:
                    reasons.append(f"stale_or_missing_funding_mark:{inv_t}")
            else:
                for idx in range(lo, hi):
                    if not bool(self.mark_valid[idx]):
                        reasons.append(f"stale_or_missing_funding_mark:{t_list[idx]}")

        return len(reasons) == 0, tuple(dict.fromkeys(reasons))

    def settlements_in(
        self,
        start_ms: int,
        end_ms: int,
        *,
        boundary_shift_ms: int = 0,
        exclude_event_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Return funding settlement events in (start_ms, end_ms] without double counting."""
        t_list = self._times_list
        if not t_list or int(end_ms) <= int(start_ms):
            return []
        shift = int(boundary_shift_ms)
        lo = bisect_right(t_list, int(start_ms) - shift)
        hi = bisect_right(t_list, int(end_ms) - shift)
        if lo >= hi:
            return []
        events = self._events
        if exclude_event_ids is None:
            return list(events[lo:hi])
        return [ev for ev in events[lo:hi] if ev["event_id"] not in exclude_event_ids]

    @staticmethod
    def cashflow_for_event(
        event: Mapping[str, Any],
        *,
        signed_pre_fill_units: float,
        multiplier: float = 1.0,
        adverse_funding_mult: float = 1.0,
        mark_field: str = "mark_price",
    ) -> float:
        """Exact settlement cashflow: -q(e-) * m * M(e) * rate(e)."""
        if not bool(event.get("mark_valid", False)):
            raise ValueError(
                f"Cannot compute funding cashflow on invalid/stale mark event {event.get('event_id')}"
            )
        mark_px = float(event[mark_field])
        rate = float(event["funding_rate"])
        if not (math.isfinite(mark_px) and mark_px > 0.0 and math.isfinite(rate)):
            raise ValueError(f"Non-finite mark ({mark_px}) or rate ({rate}) in funding event")
        cf = -float(signed_pre_fill_units) * float(multiplier) * mark_px * rate
        if adverse_funding_mult != 1.0 and cf < 0.0:
            cf *= float(adverse_funding_mult)
        return float(cf)

    def boundary_sensitivity_report(
        self,
        *,
        signed_units: float,
        entry_ms: int,
        exit_ms: int,
        multiplier: float = 1.0,
        shifts_ms: Sequence[int] = V2_BOUNDARY_SENSITIVITY_MS,
    ) -> dict[str, Any]:
        """Stress ambiguous +-100ms fill-vs-settlement boundary ordering and mark OHLC range."""
        by_shift: dict[str, dict[str, Any]] = {}
        for sh in shifts_ms:
            evs = self.settlements_in(entry_ms, exit_ms, boundary_shift_ms=int(sh))
            total_cf = sum(
                self.cashflow_for_event(ev, signed_pre_fill_units=signed_units, multiplier=multiplier)
                for ev in evs
                if ev["mark_valid"]
            )
            by_shift[f"{int(sh):+d}ms"] = {
                "n_events": len(evs),
                "event_ids": [ev["event_id"] for ev in evs],
                "cashflow_usdt": float(total_cf),
            }
        base_evs = self.settlements_in(entry_ms, exit_ms, boundary_shift_ms=0)
        mark_bounds: dict[str, float] = {}
        for mf in ("mark_low", "mark_price", "mark_high"):
            mark_bounds[mf] = float(
                sum(
                    self.cashflow_for_event(
                        ev,
                        signed_pre_fill_units=signed_units,
                        multiplier=multiplier,
                        mark_field=mf if mf in ev and pd.notna(ev[mf]) else "mark_price",
                    )
                    for ev in base_evs
                    if ev["mark_valid"]
                )
            )
        cfs = [v["cashflow_usdt"] for v in by_shift.values()]
        return {
            "by_shift": by_shift,
            "max_abs_shift_delta_usdt": float(max(cfs) - min(cfs)) if cfs else 0.0,
            "mark_ohlc_sensitivity_usdt": mark_bounds,
            "mark_status": ASOF_MARK_PROXY_LABEL,
        }


def build_funding_ledger_v2(
    funding_df: pd.DataFrame,
    mark_klines_df: pd.DataFrame,
    *,
    symbol: str,
    coverage_spec: FundingCoverageSpec | None = None,
    funding_binding: DatasetSchemaBinding | None = None,
    mark_binding: DatasetSchemaBinding | None = None,
    max_mark_age_ms: int = V2_MAX_FUNDING_MARK_AGE_MS,
    jitter_tolerance_ms: int = V2_DEFAULT_JITTER_TOL_MS,
    feature_release_verified: bool | None = None,
    feature_release_delay_ms: int = 0,
    mark_source: str = "perp_mark_klines_5m",
) -> FundingLedgerV2:
    """Build schema-bound FundingLedgerV2 with ASOF_MARK_PROXY and coverage/cadence verification."""
    f_bind = funding_binding or CANONICAL_SCHEMA_BINDINGS["perp_funding_settlement"]
    m_bind = mark_binding or CANONICAL_SCHEMA_BINDINGS["perp_mark_klines_5m"]

    t_col = f_bind.field_by_logical("raw_event_ms").physical_col
    r_col = f_bind.field_by_logical("signed_fraction_per_settlement").physical_col
    iv_col = f_bind.field_by_logical("cadence_hours").physical_col
    pub_col = f_bind.field_by_logical("publication_available_ms").physical_col

    m_open_col = m_bind.field_by_logical("bar_start_ms").physical_col
    m_end_col = m_bind.field_by_logical("bar_end_ms").physical_col
    m_avail_col = m_bind.field_by_logical("available_ms").physical_col
    m_close_col = m_bind.field_by_logical("close").physical_col

    eff_rel_verified = (
        f_bind.signal_release_verified
        if feature_release_verified is None
        else bool(feature_release_verified)
    )
    disabled_reason = None if eff_rel_verified else "UNVERIFIED_PUBLICATION_LATENCY"

    cols_out = [
        "event_id",
        "symbol",
        "funding_time_ms",
        "funding_rate",
        "interval_hours",
        "feature_release_ms",
        "mark_price",
        "mark_open",
        "mark_high",
        "mark_low",
        "mark_end_ms",
        "mark_available_ms",
        "mark_age_ms",
        "mark_source",
        "mark_status",
        "mark_valid",
    ]

    # Verify schema binding strictly (no alias guessing; strict < W wall check).
    if not funding_df.empty:
        verify_dataframe_schema(
            funding_df, f_bind, strict_types=False, check_wall=True, require_all_bound_cols=False
        )
        for req_c in (t_col, r_col):
            if req_c not in funding_df.columns:
                raise SchemaBindingError(
                    f"funding_df missing bound column '{req_c}' (no alias guessing)"
                )
    if not mark_klines_df.empty:
        verify_dataframe_schema(
            mark_klines_df, m_bind, strict_types=False, check_wall=True, require_all_bound_cols=False
        )
        for req_c in (m_open_col, m_close_col):
            if req_c not in mark_klines_df.columns:
                raise SchemaBindingError(
                    f"mark_klines_df missing bound column '{req_c}' (no alias guessing)"
                )

    if funding_df.empty:
        cov_status = coverage_spec.coverage_status if coverage_spec is not None else "UNKNOWN"
        empty_gaps: list[tuple[int, int, int, int]] = []
        if coverage_spec is not None and coverage_spec.coverage_status == "EVIDENCED_COMPLETE":
            exp_ms = int(coverage_spec.expected_cadence_hours or 8) * HOUR_MS
            span_ms = int(coverage_spec.coverage_end_ms - coverage_spec.coverage_start_ms)
            if span_ms > exp_ms + int(coverage_spec.jitter_tolerance_ms):
                empty_gaps.append(
                    (
                        int(coverage_spec.coverage_start_ms),
                        int(coverage_spec.coverage_end_ms),
                        exp_ms,
                        span_ms,
                    )
                )
        audit = FundingAuditSummary(
            symbol=str(symbol),
            funding_binding_digest=f_bind.binding_digest(),
            mark_binding_digest=m_bind.binding_digest(),
            mark_price_status=ASOF_MARK_PROXY_LABEL,
            feature_release_verified=eff_rel_verified,
            feature_disabled_reason=disabled_reason,
            coverage_status=cov_status,
            n_events=0,
            duplicate_times=(),
            conflicting_duplicate_times=(),
            cadence_gap_intervals=tuple(empty_gaps),
            stale_or_missing_mark_times=(),
            observed_cadence_hours=(),
            max_mark_age_ms=None,
        )
        return FundingLedgerV2(
            pd.DataFrame(columns=cols_out),
            symbol=symbol,
            coverage_spec=coverage_spec,
            audit=audit,
        )

    raw_times = pd.to_numeric(funding_df[t_col], errors="raise").to_numpy(dtype="int64")
    raw_rates = pd.to_numeric(funding_df[r_col], errors="raise").to_numpy(dtype="float64")
    _assert_strict_lt_wall_array(raw_times, label="funding_time_ms")
    if not np.all(np.isfinite(raw_rates)):
        raise SchemaBindingError("funding_rate contains non-finite values")

    if pub_col in funding_df.columns:
        raw_pub = pd.to_numeric(funding_df[pub_col], errors="raise").to_numpy(dtype="int64")
        _assert_strict_lt_wall_array(raw_pub, label="funding.available_ms")
    else:
        raw_pub = raw_times

    if iv_col in funding_df.columns:
        raw_ivs = pd.to_numeric(funding_df[iv_col], errors="coerce").to_numpy(dtype="float64")
    else:
        raw_ivs = np.full(len(raw_times), np.nan, dtype="float64")

    if len(raw_times) > 1 and not bool(np.all(raw_times[1:] >= raw_times[:-1])):
        order = np.argsort(raw_times, kind="mergesort")
        raw_times = raw_times[order]
        raw_rates = raw_rates[order]
        raw_pub = raw_pub[order]
        raw_ivs = raw_ivs[order]

    # Detect exact vs conflicting duplicate settlement timestamps (never silently dropped).
    dup_times: list[int] = []
    conflicting_dup_times: list[int] = []
    dup_pos = np.flatnonzero(raw_times[1:] == raw_times[:-1]) if len(raw_times) > 1 else np.empty(0, dtype="intp")
    if len(dup_pos) > 0:
        n_raw = len(raw_times)
        seen_end = -1
        for pos in dup_pos.tolist():
            if pos < seen_end:
                continue
            t_int = int(raw_times[pos])
            end = pos + 2
            while end < n_raw and raw_times[end] == t_int:
                end += 1
            seen_end = end
            dup_times.append(t_int)
            rates_u = raw_rates[pos:end]
            ivs_slice = raw_ivs[pos:end]
            ivs_u = ivs_slice[~np.isnan(ivs_slice)]
            rate_conflict = float(np.max(rates_u) - np.min(rates_u)) > 1e-15
            iv_conflict = len(ivs_u) > 1 and float(np.max(ivs_u) - np.min(ivs_u)) > 1e-9
            if rate_conflict or iv_conflict:
                conflicting_dup_times.append(t_int)
        keep_mask = np.empty(n_raw, dtype=bool)
        keep_mask[0] = True
        keep_mask[1:] = raw_times[1:] != raw_times[:-1]
        times_arr = raw_times[keep_mask]
        rates_arr = raw_rates[keep_mask]
        pub_arr = raw_pub[keep_mask]
        iv_arr = raw_ivs[keep_mask]
    else:
        times_arr = raw_times
        rates_arr = raw_rates
        pub_arr = raw_pub
        iv_arr = raw_ivs

    n_dedup = len(times_arr)
    eff_tol = (
        int(coverage_spec.jitter_tolerance_ms)
        if coverage_spec is not None
        else int(jitter_tolerance_ms)
    )
    fallback_cadence = (
        int(coverage_spec.expected_cadence_hours)
        if (coverage_spec is not None and coverage_spec.expected_cadence_hours is not None)
        else 8
    )

    inferred_iv = np.empty(n_dedup, dtype="int64")
    cadence_gaps: list[tuple[int, int, int, int]] = []
    for i in range(n_dedup):
        if np.isfinite(iv_arr[i]) and iv_arr[i] > 0:
            inferred_iv[i] = round(iv_arr[i])
        elif i + 1 < n_dedup:
            inferred_iv[i] = max(1, round((times_arr[i + 1] - times_arr[i]) / HOUR_MS))
        elif i > 0:
            inferred_iv[i] = inferred_iv[i - 1]
        else:
            inferred_iv[i] = fallback_cadence

    for i in range(1, n_dedup):
        actual_dt = int(times_arr[i] - times_arr[i - 1])
        exp_prev = int(inferred_iv[i - 1]) * HOUR_MS
        exp_curr = int(inferred_iv[i]) * HOUR_MS
        # On Binance cadence transitions (e.g., SOL 8h->4h->2h->8h), the boundary step may equal
        # either the outgoing or incoming cadence; any other gap is a missing settlement event.
        if abs(actual_dt - exp_prev) > eff_tol and abs(actual_dt - exp_curr) > eff_tol:
            cadence_gaps.append((int(times_arr[i - 1]), int(times_arr[i]), exp_prev, actual_dt))

    if (
        coverage_spec is not None
        and coverage_spec.coverage_status == "EVIDENCED_COMPLETE"
        and n_dedup > 0
    ):
        lead_exp = int(inferred_iv[0]) * HOUR_MS
        lead_dt = int(times_arr[0] - coverage_spec.coverage_start_ms)
        if lead_dt > lead_exp + eff_tol:
            cadence_gaps.append(
                (int(coverage_spec.coverage_start_ms), int(times_arr[0]), lead_exp, lead_dt)
            )
        trail_exp = int(inferred_iv[-1]) * HOUR_MS
        trail_dt = int(coverage_spec.coverage_end_ms - times_arr[-1])
        if trail_dt > trail_exp + eff_tol:
            cadence_gaps.append(
                (int(times_arr[-1]), int(coverage_spec.coverage_end_ms), trail_exp, trail_dt)
            )

    # Join latest COMPLETED mark bar where mark_end_ms <= e AND mark_available_ms <= e.
    if mark_klines_df.empty:
        mark_price = np.full(n_dedup, np.nan, dtype="float64")
        mark_open = np.full(n_dedup, np.nan, dtype="float64")
        mark_high = np.full(n_dedup, np.nan, dtype="float64")
        mark_low = np.full(n_dedup, np.nan, dtype="float64")
        mark_end_arr = np.full(n_dedup, np.nan, dtype="float64")
        mark_av_arr = np.full(n_dedup, np.nan, dtype="float64")
        mark_age_arr = np.full(n_dedup, np.nan, dtype="float64")
        mark_ok_arr = np.zeros(n_dedup, dtype=bool)
    else:
        m = mark_klines_df
        m_open_ms = pd.to_numeric(m[m_open_col], errors="raise").to_numpy(dtype="int64")
        if m_end_col in m.columns:
            m_end_ms = pd.to_numeric(m[m_end_col], errors="raise").to_numpy(dtype="int64")
        else:
            m_end_ms = m_open_ms + FIVE_MIN_MS
        if m_avail_col in m.columns:
            m_avail_ms = pd.to_numeric(m[m_avail_col], errors="raise").to_numpy(dtype="int64")
        else:
            m_avail_ms = m_end_ms.copy()
        _assert_strict_lt_wall_array(m_open_ms, label="mark_klines.open_ms")
        _assert_strict_lt_wall_array(m_avail_ms, label="mark_klines.available_ms")

        m_ready_ms = np.maximum(m_end_ms, m_avail_ms)
        m_close_v = pd.to_numeric(m[m_close_col], errors="coerce").to_numpy(dtype="float64")
        m_open_v = (
            pd.to_numeric(m["open"], errors="coerce").to_numpy(dtype="float64")
            if "open" in m.columns
            else m_close_v
        )
        m_high_v = (
            pd.to_numeric(m["high"], errors="coerce").to_numpy(dtype="float64")
            if "high" in m.columns
            else m_close_v
        )
        m_low_v = (
            pd.to_numeric(m["low"], errors="coerce").to_numpy(dtype="float64")
            if "low" in m.columns
            else m_close_v
        )

        valid_m = (
            np.isfinite(m_close_v)
            & (m_close_v > 0.0)
            & (m_end_ms == m_open_ms + FIVE_MIN_MS)
            & (m_avail_ms >= m_end_ms)
        )
        if not bool(valid_m.all()):
            m_ready_ms = m_ready_ms[valid_m]
            m_end_ms = m_end_ms[valid_m]
            m_avail_ms = m_avail_ms[valid_m]
            m_close_v = m_close_v[valid_m]
            m_open_v = m_open_v[valid_m]
            m_high_v = m_high_v[valid_m]
            m_low_v = m_low_v[valid_m]

        n_m = len(m_ready_ms)
        if n_m == 0:
            mark_price = np.full(n_dedup, np.nan, dtype="float64")
            mark_open = np.full(n_dedup, np.nan, dtype="float64")
            mark_high = np.full(n_dedup, np.nan, dtype="float64")
            mark_low = np.full(n_dedup, np.nan, dtype="float64")
            mark_end_arr = np.full(n_dedup, np.nan, dtype="float64")
            mark_av_arr = np.full(n_dedup, np.nan, dtype="float64")
        else:
            if n_m > 1 and not bool(np.all(m_ready_ms[1:] > m_ready_ms[:-1])):
                m_clean = (
                    pd.DataFrame(
                        {
                            "_m_ready_ms": m_ready_ms,
                            "mark_end_ms": m_end_ms,
                            "mark_available_ms": m_avail_ms,
                            "mark_price": m_close_v,
                            "mark_open": m_open_v,
                            "mark_high": m_high_v,
                            "mark_low": m_low_v,
                        }
                    )
                    .sort_values(["_m_ready_ms", "mark_end_ms"], kind="mergesort")
                    .drop_duplicates(subset=["_m_ready_ms"], keep="last")
                )
                m_ready_ms = m_clean["_m_ready_ms"].to_numpy(dtype="int64")
                m_end_ms = m_clean["mark_end_ms"].to_numpy(dtype="int64")
                m_avail_ms = m_clean["mark_available_ms"].to_numpy(dtype="int64")
                m_close_v = m_clean["mark_price"].to_numpy(dtype="float64")
                m_open_v = m_clean["mark_open"].to_numpy(dtype="float64")
                m_high_v = m_clean["mark_high"].to_numpy(dtype="float64")
                m_low_v = m_clean["mark_low"].to_numpy(dtype="float64")

            pos = np.searchsorted(m_ready_ms, times_arr, side="right") - 1
            matched = pos >= 0
            safe_pos = np.where(matched, pos, 0)
            mark_price = np.where(matched, m_close_v[safe_pos], np.nan)
            mark_open = np.where(matched, m_open_v[safe_pos], np.nan)
            mark_high = np.where(matched, m_high_v[safe_pos], np.nan)
            mark_low = np.where(matched, m_low_v[safe_pos], np.nan)
            mark_end_arr = np.where(matched, m_end_ms[safe_pos].astype("float64"), np.nan)
            mark_av_arr = np.where(matched, m_avail_ms[safe_pos].astype("float64"), np.nan)

        mark_age_arr = times_arr.astype("float64") - mark_end_arr
        mark_ok_arr = (
            np.isfinite(mark_price)
            & (mark_price > 0.0)
            & np.isfinite(mark_end_arr)
            & np.isfinite(mark_av_arr)
            & (mark_end_arr <= times_arr)
            & (mark_av_arr <= times_arr)
            & (mark_age_arr >= 0.0)
            & (mark_age_arr <= float(max_mark_age_ms))
        )

    feat_rel = (
        (pub_arr + int(feature_release_delay_ms)).astype("float64")
        if eff_rel_verified
        else np.full(n_dedup, np.nan, dtype="float64")
    )
    if eff_rel_verified and len(feat_rel) > 0:
        _assert_strict_lt_wall_array(feat_rel.astype("int64"), label="funding.feature_release_ms")

    event_ids = [f"{symbol}:{int(t)}:{i}" for i, t in enumerate(times_arr.tolist())]
    out_df = pd.DataFrame(
        {
            "event_id": event_ids,
            "symbol": [str(symbol)] * n_dedup,
            "funding_time_ms": times_arr,
            "funding_rate": rates_arr,
            "interval_hours": inferred_iv,
            "feature_release_ms": feat_rel,
            "mark_price": mark_price,
            "mark_open": mark_open,
            "mark_high": mark_high,
            "mark_low": mark_low,
            "mark_end_ms": mark_end_arr,
            "mark_available_ms": mark_av_arr,
            "mark_age_ms": mark_age_arr,
            "mark_source": [str(mark_source)] * n_dedup,
            "mark_status": [ASOF_MARK_PROXY_LABEL] * n_dedup,
            "mark_valid": mark_ok_arr,
        }
    )

    stale_times = tuple(int(times_arr[i]) for i in range(len(times_arr)) if not bool(mark_ok_arr[i]))
    valid_ages = mark_age_arr[mark_ok_arr]
    max_age_i = int(np.max(valid_ages)) if len(valid_ages) > 0 else None
    cov_status = coverage_spec.coverage_status if coverage_spec is not None else "UNKNOWN"

    audit = FundingAuditSummary(
        symbol=str(symbol),
        funding_binding_digest=f_bind.binding_digest(),
        mark_binding_digest=m_bind.binding_digest(),
        mark_price_status=ASOF_MARK_PROXY_LABEL,
        feature_release_verified=eff_rel_verified,
        feature_disabled_reason=disabled_reason,
        coverage_status=cov_status,
        n_events=len(out_df),
        duplicate_times=tuple(dup_times),
        conflicting_duplicate_times=tuple(conflicting_dup_times),
        cadence_gap_intervals=tuple(cadence_gaps),
        stale_or_missing_mark_times=stale_times,
        observed_cadence_hours=tuple(sorted({int(x) for x in inferred_iv.tolist()})),
        max_mark_age_ms=max_age_i,
    )
    return FundingLedgerV2(out_df[cols_out], symbol=symbol, coverage_spec=coverage_spec, audit=audit)


__all__ = [
    "FundingAuditSummary",
    "FundingCoverageSpec",
    "FundingLedger",
    "FundingLedgerV2",
    "build_funding_ledger",
    "build_funding_ledger_v2",
]
