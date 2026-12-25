"""Canonical pooled multi-window ranking and diagnostic helpers (V4-A1)."""

from __future__ import annotations

from ._diagnostics.pooling import (
    _select_window_jobs,
    pool_multi_window_daily,
    rank_strategy_rows,
    validate_pooled_aggregate,
)
from ._diagnostics.reporting import (
    _compare_matched_context_field,
    compare_fees_and_netting,
    summarize_jobs_payload,
)
from ._diagnostics.returns import (
    align_btc_and_portfolio_daily,
    btc_turnover_share_pct,
    utc_close_daily_returns,
)
from ._diagnostics.validation import (
    _MATCHED_NETTING_CONTEXT_FIELDS,
    _MATCHED_NETTING_REQUIRED_FIELDS,
    BASE_3W_WINDOWS,
    DAY_MS,
    MIN_EPOCH_MS,
    REQUIRED_TURNOVER_COLS,
    _normalize_utc_date_key,
    _require_exact_bool,
    _require_exact_int,
    _require_finite_float,
    format_variant_label,
)

__all__ = [
    "BASE_3W_WINDOWS",
    "DAY_MS",
    "MIN_EPOCH_MS",
    "REQUIRED_TURNOVER_COLS",
    "_MATCHED_NETTING_CONTEXT_FIELDS",
    "_MATCHED_NETTING_REQUIRED_FIELDS",
    "_compare_matched_context_field",
    "_normalize_utc_date_key",
    "_require_exact_bool",
    "_require_exact_int",
    "_require_finite_float",
    "_select_window_jobs",
    "align_btc_and_portfolio_daily",
    "btc_turnover_share_pct",
    "compare_fees_and_netting",
    "format_variant_label",
    "pool_multi_window_daily",
    "rank_strategy_rows",
    "summarize_jobs_payload",
    "utc_close_daily_returns",
    "validate_pooled_aggregate",
]
