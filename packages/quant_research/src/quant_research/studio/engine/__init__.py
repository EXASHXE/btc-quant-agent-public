"""The scalar compatibility entry point and Studio share this tape."""

from .diagnostics import (
    align_btc_and_portfolio_daily,
    btc_turnover_share_pct,
    compare_fees_and_netting,
    pool_multi_window_daily,
    rank_strategy_rows,
    summarize_jobs_payload,
    utc_close_daily_returns,
    validate_pooled_aggregate,
)
from .tape import PreparedMarketTape, prepare_market_tape

__all__ = [
    "PreparedMarketTape",
    "align_btc_and_portfolio_daily",
    "btc_turnover_share_pct",
    "compare_fees_and_netting",
    "pool_multi_window_daily",
    "prepare_market_tape",
    "rank_strategy_rows",
    "summarize_jobs_payload",
    "utc_close_daily_returns",
    "validate_pooled_aggregate",
]
