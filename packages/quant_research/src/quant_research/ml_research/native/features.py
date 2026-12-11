"""Outcome-blind causal feature loader (4h + 1d as-of join) and fold-local preprocessor.

Strictly enforces:
- Pre-holdout cutoff (< 1777593600000 / 2026-05-01T00:00:00Z).
- Whitelisted feature-store columns only; zero forward targets, labels, or outcome columns.
- Exact 4h bar-close UTC alignment (decision_ms == available_ms == close_ms == open_ms + 4h).
- Strict causal 1d -> 4h as-of join (1d.available_ms <= 4h.available_ms, zero future peeking).
- Structural null preservation for BTCUSDT cross-asset features (1[s != BTC] gated).
- Explicit binary missingness flags for global_ls_log_ratio & taker_ls_vol_log_ratio.
- Fold-local 1%/99% winsorization, median imputation, RobustScaler, collinearity pruning
  (|r| > 0.90), p_eff <= 14 cap, and hierarchical partial-pooling design matrix construction.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from ...ml_data.feature_store.reader import FeatureStoreReader
from .protocol import (
    A3_MISSINGNESS_INDICATORS,
    A3_MISSINGNESS_SOURCE_FEATURES,
    A4_CROSS_ASSET_4H_NON_BTC_GATED,
    A4_REGIME_1D_ASOF_RAW_FEATURES,
    ABLATION_RUNG_FEATURES,
    BAR_4H_MS,
    CANONICAL_DOMAIN_START_MS,
    CANONICAL_HOLDOUT_CUTOFF_MS,
    COLLINEARITY_ABS_CORR_MAX,
    CORE_SYMBOLS,
    DOMAIN_PRIORITY_REPRESENTATIVES,
    EXCLUDED_FEATURES,
    FEATURE_STORE_ROOT,
    FEATURE_WINSOR_QUANTILES,
    FROZEN_SOURCE_PINS,
    INCLUDED_4H_FEATURES,
    MAX_EFFECTIVE_FEATURES_P_EFF,
    OVERLAP_SAMPLE_WEIGHT,
    PARTIAL_POOLING_DEVIATION_SCALE,
    PARTIAL_POOLING_KEY_FEATURES,
    PURGE_MS,
    sha256_file,
)

RungName = Literal["A1", "A2", "A3", "A4_CORE"]
PoolingMode = Literal["partial", "universal", "unpooled"]

FORBIDDEN_OUTCOME_TOKENS: tuple[str, ...] = (
    "target",
    "label",
    "forward",
    "future",
    "outcome",
    "y_true",
    "y_val",
    "realized_return",
    "next_open",
    "exit_price",
    "pnl",
    "trade_net_r",
)

APPROVED_4H_METADATA_COLS: tuple[str, ...] = (
    "symbol",
    "frame",
    "open_ms",
    "close_ms",
    "available_ms",
)
APPROVED_1D_METADATA_COLS: tuple[str, ...] = (
    "symbol",
    "frame",
    "open_ms",
    "close_ms",
    "available_ms",
)
APPROVED_4H_READ_COLUMNS: frozenset[str] = frozenset(APPROVED_4H_METADATA_COLS) | frozenset(
    INCLUDED_4H_FEATURES
)
APPROVED_1D_READ_COLUMNS: frozenset[str] = frozenset(APPROVED_1D_METADATA_COLS) | frozenset(
    A4_REGIME_1D_ASOF_RAW_FEATURES
)


class CausalLeakageError(ValueError):
    """Raised on any causal boundary, purge, holdout, or fold-local transform violation."""

    disposition: str = "INCONCLUSIVE"


class OutcomeAccessBlockedError(PermissionError):
    """Raised whenever forbidden outcome/label/return access is attempted in blind mode."""

    disposition: str = "INCONCLUSIVE"

    def __init__(self, message: str, *, error_code: str = "OUTCOME_ACCESS_BLOCKED") -> None:
        super().__init__(message)
        self.error_code = error_code


def assert_columns_outcome_blind(columns: Sequence[str], *, allowed: frozenset[str] | None = None) -> None:
    """Fail closed if any requested or loaded column is excluded or outcome-bearing."""
    excluded_set = set(EXCLUDED_FEATURES)
    for col in columns:
        low = col.casefold()
        for tok in FORBIDDEN_OUTCOME_TOKENS:
            if tok in low:
                raise OutcomeAccessBlockedError(
                    f"Forbidden outcome-bearing column requested in blind path: {col!r}"
                )
        if col in excluded_set:
            raise CausalLeakageError(
                f"Explicitly excluded R1.1 feature requested in design matrix: {col!r}"
            )
        if allowed is not None and col not in allowed:
            raise OutcomeAccessBlockedError(
                f"Unapproved column requested from feature store: {col!r}"
            )


def _read_parquet_files_direct(
    files: Sequence[Path],
    *,
    columns: Sequence[str],
) -> pd.DataFrame:
    """Read monthly Parquet partitions directly via pq.ParquetFile (no hive dict conflicts)."""
    if not files:
        return pd.DataFrame(columns=list(columns))
    tables = [pq.ParquetFile(fp).read(columns=list(columns)) for fp in files]
    combined = pa.concat_tables(tables) if len(tables) > 1 else tables[0]
    return combined.to_pandas()


def causal_asof_join_1d_to_4h(
    df_4h: pd.DataFrame,
    df_1d: pd.DataFrame,
    *,
    holdout_cutoff_ms: int = CANONICAL_HOLDOUT_CUTOFF_MS,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Strictly causal as-of join of closed 1d context onto 4h anchor bars per symbol.

    Guarantees 1d.available_ms <= 4h.available_ms for every single joined row (0 violations).
    """
    if df_4h.empty:
        raise CausalLeakageError("Empty 4h anchor frame supplied to causal_asof_join_1d_to_4h")

    if int(df_4h["available_ms"].max()) >= holdout_cutoff_ms:
        raise CausalLeakageError(
            f"4h anchor contains row >= holdout_cutoff_ms ({holdout_cutoff_ms})"
        )
    if not df_1d.empty and int(df_1d["available_ms"].max()) >= holdout_cutoff_ms:
        raise CausalLeakageError(
            f"1d context contains row >= holdout_cutoff_ms ({holdout_cutoff_ms})"
        )

    # Verify exact 4h UTC alignment and bar-close equality
    avail_4h = df_4h["available_ms"].to_numpy(dtype=np.int64)
    if np.any(avail_4h % BAR_4H_MS != 0):
        raise CausalLeakageError("4h anchor available_ms is not UTC 4h-aligned")
    if "close_ms" in df_4h.columns and not np.array_equal(
        avail_4h, df_4h["close_ms"].to_numpy(dtype=np.int64)
    ):
        raise CausalLeakageError("4h anchor violates decision_ms == available_ms == close_ms")
    if "open_ms" in df_4h.columns and not np.array_equal(
        avail_4h, df_4h["open_ms"].to_numpy(dtype=np.int64) + BAR_4H_MS
    ):
        raise CausalLeakageError("4h anchor violates close_ms == open_ms + 14_400_000")

    joined_parts: list[pd.DataFrame] = []
    causal_violations = 0
    matched_rows = 0
    total_rows = 0
    max_lag_ms = 0
    min_lag_ms: int | None = None

    rename_1d = {col: f"d1_{col}" for col in A4_REGIME_1D_ASOF_RAW_FEATURES}

    for sym in sorted(df_4h["symbol"].unique()):
        left = df_4h.loc[df_4h["symbol"] == sym].sort_values("available_ms", kind="mergesort").copy()
        left["decision_ms"] = left["available_ms"].astype(np.int64)
        right_src = df_1d.loc[df_1d["symbol"] == sym]
        if right_src.empty:
            for dst in rename_1d.values():
                left[dst] = np.nan
            left["d1_available_ms"] = pd.NA
            joined_parts.append(left)
            total_rows += len(left)
            continue

        right = (
            right_src[["available_ms", *A4_REGIME_1D_ASOF_RAW_FEATURES]]
            .sort_values("available_ms", kind="mergesort")
            .rename(columns={"available_ms": "d1_available_ms", **rename_1d})
            .copy()
        )
        right["d1_available_ms"] = right["d1_available_ms"].astype(np.int64)
        merged = pd.merge_asof(
            left,
            right,
            left_on="decision_ms",
            right_on="d1_available_ms",
            direction="backward",
            allow_exact_matches=True,
        )

        valid_mask = merged["d1_available_ms"].notna()
        if valid_mask.any():
            lags = (
                merged.loc[valid_mask, "decision_ms"].to_numpy(dtype=np.int64)
                - merged.loc[valid_mask, "d1_available_ms"].to_numpy(dtype=np.int64)
            )
            bad = int(np.sum(lags < 0))
            causal_violations += bad
            if bad > 0:
                raise CausalLeakageError(
                    f"Causal 1d->4h join violation on {sym}: {bad} rows have d1.available_ms > 4h.available_ms"
                )
            matched_rows += int(valid_mask.sum())
            sym_max_lag = int(lags.max())
            sym_min_lag = int(lags.min())
            max_lag_ms = max(max_lag_ms, sym_max_lag)
            min_lag_ms = sym_min_lag if min_lag_ms is None else min(min_lag_ms, sym_min_lag)
        total_rows += len(merged)
        joined_parts.append(merged)

    out = pd.concat(joined_parts, ignore_index=True)
    out = out.sort_values(["decision_ms", "symbol"], kind="mergesort").reset_index(drop=True)
    diagnostics = {
        "total_4h_rows": total_rows,
        "matched_1d_rows": matched_rows,
        "match_rate": (matched_rows / total_rows) if total_rows else 0.0,
        "causal_violations": causal_violations,
        "min_lag_ms": min_lag_ms,
        "max_lag_ms": max_lag_ms,
    }
    return out, diagnostics


class OutcomeBlindFeatureLoader:
    """Read-only, pre-cutoff, strictly outcome-blind loader for DATA04 R2 v2 feature store."""

    def __init__(
        self,
        store_root: Path | str = FEATURE_STORE_ROOT,
        *,
        verify_source_pins: bool = True,
    ) -> None:
        self.reader = FeatureStoreReader(store_root, enforce_research_boundary=True)
        self.store_root = self.reader.store_root
        self.verify_source_pins = verify_source_pins

    def verify_store_integrity(self) -> dict[str, Any]:
        """Verify feature_store_manifest & feature_registry_manifest SHA-256 and hashes."""
        store_sha = sha256_file(self.reader.manifest_path)
        reg_sha = sha256_file(self.reader.registry_manifest_path)
        manifest = self.reader.load_manifest()
        registry = self.reader.load_registry_manifest()

        content_hash = manifest.get("reproducible_content_hash")
        registry_hash = registry.get("registry_hash")
        if self.verify_source_pins:
            if store_sha != FROZEN_SOURCE_PINS["feature_store_manifest_sha256"]:
                raise CausalLeakageError(
                    f"Feature store manifest SHA-256 mismatch: {store_sha}"
                )
            if reg_sha != FROZEN_SOURCE_PINS["feature_registry_manifest_sha256"]:
                raise CausalLeakageError(
                    f"Feature registry manifest SHA-256 mismatch: {reg_sha}"
                )
            if content_hash != FROZEN_SOURCE_PINS["feature_store_reproducible_content_hash"]:
                raise CausalLeakageError(
                    f"Feature store reproducible_content_hash mismatch: {content_hash}"
                )
            if registry_hash != FROZEN_SOURCE_PINS["feature_registry_hash"]:
                raise CausalLeakageError(
                    f"Feature registry hash mismatch: {registry_hash}"
                )

        # Verify zero holdout partitions exist in active store manifest
        max_period_end = 0
        for part in manifest.get("partitions", ()):
            p_start = int(part["period_start_ms"])
            p_end = int(part["period_end_ms"])
            if p_start >= CANONICAL_HOLDOUT_CUTOFF_MS or p_end > CANONICAL_HOLDOUT_CUTOFF_MS:
                raise CausalLeakageError(
                    f"Feature store manifest contains holdout-overlapping partition: {part}"
                )
            max_period_end = max(max_period_end, p_end)

        return {
            "store_root": str(self.store_root),
            "feature_store_manifest_sha256": store_sha,
            "feature_registry_manifest_sha256": reg_sha,
            "reproducible_content_hash": content_hash,
            "registry_hash": registry_hash,
            "total_partitions": len(manifest.get("partitions", ())),
            "total_rows": int(manifest.get("total_rows", 0)),
            "max_period_end_ms": max_period_end,
            "pins_verified": self.verify_source_pins,
        }

    def load_symbol_panel_blind(
        self,
        symbol: str,
        *,
        start_ms: int = CANONICAL_DOMAIN_START_MS,
        end_ms: int = CANONICAL_HOLDOUT_CUTOFF_MS,
    ) -> tuple[pd.DataFrame, dict[str, Any]]:
        """Load strictly pre-cutoff approved 4h + 1d as-of features for a single symbol."""
        if end_ms > CANONICAL_HOLDOUT_CUTOFF_MS:
            raise CausalLeakageError(
                f"Requested end_ms ({end_ms}) exceeds holdout cutoff ({CANONICAL_HOLDOUT_CUTOFF_MS})"
            )
        if start_ms >= CANONICAL_HOLDOUT_CUTOFF_MS:
            raise CausalLeakageError(
                f"Requested start_ms ({start_ms}) overlaps holdout (>= {CANONICAL_HOLDOUT_CUTOFF_MS})"
            )

        cols_4h = (*APPROVED_4H_METADATA_COLS, *INCLUDED_4H_FEATURES)
        cols_1d = (*APPROVED_1D_METADATA_COLS, *A4_REGIME_1D_ASOF_RAW_FEATURES)
        assert_columns_outcome_blind(cols_4h, allowed=APPROVED_4H_READ_COLUMNS)
        assert_columns_outcome_blind(cols_1d, allowed=APPROVED_1D_READ_COLUMNS)

        files_4h = self.reader.list_partition_files(
            venue="binance",
            market_type="perp",
            symbol=symbol,
            frame="4h",
            start_ms=start_ms,
            end_ms=end_ms,
        )
        # Include 2021-12 1d warmup so 2022-01-01T00:00:00Z has causal 1d context
        d1_start = max(0, start_ms - 31 * 86_400_000)
        files_1d = self.reader.list_partition_files(
            venue="binance",
            market_type="perp",
            symbol=symbol,
            frame="1d",
            start_ms=d1_start,
            end_ms=end_ms,
        )

        df_4h = _read_parquet_files_direct(files_4h, columns=cols_4h)
        df_1d = _read_parquet_files_direct(files_1d, columns=cols_1d)

        # Strict half-open domain filtering [start_ms, end_ms) & pre-holdout enforcement
        if not df_4h.empty:
            if int(df_4h["available_ms"].max()) >= CANONICAL_HOLDOUT_CUTOFF_MS:
                raise CausalLeakageError(
                    f"4h partition for {symbol} contains available_ms >= holdout_cutoff_ms"
                )
            df_4h = df_4h.loc[
                (df_4h["available_ms"] >= start_ms) & (df_4h["available_ms"] < end_ms)
            ].reset_index(drop=True)
        if not df_1d.empty:
            if int(df_1d["available_ms"].max()) >= CANONICAL_HOLDOUT_CUTOFF_MS:
                raise CausalLeakageError(
                    f"1d partition for {symbol} contains available_ms >= holdout_cutoff_ms"
                )
            df_1d = df_1d.loc[df_1d["available_ms"] < end_ms].reset_index(drop=True)

        joined, join_diag = causal_asof_join_1d_to_4h(
            df_4h, df_1d, holdout_cutoff_ms=CANONICAL_HOLDOUT_CUTOFF_MS
        )

        # Verify BTCUSDT structural null preservation on cross-asset columns
        btc_non_null_cross = 0
        if symbol == "BTCUSDT":
            for col in A4_CROSS_ASSET_4H_NON_BTC_GATED:
                btc_non_null_cross += int(joined[col].notna().sum())
            if btc_non_null_cross > 0:
                raise CausalLeakageError(
                    f"BTCUSDT cross-asset structural null contract violated: {btc_non_null_cross} non-nulls"
                )

        meta = {
            "symbol": symbol,
            "files_4h": len(files_4h),
            "files_1d": len(files_1d),
            "rows_4h": len(joined),
            "min_available_ms": int(joined["available_ms"].min()) if not joined.empty else None,
            "max_available_ms": int(joined["available_ms"].max()) if not joined.empty else None,
            "btc_structural_null_violations": btc_non_null_cross,
            "join_diagnostics": join_diag,
        }
        return joined, meta


@dataclass(frozen=True, slots=True)
class FittedFeatureStats:
    """Fold-local feature scaling parameters fit strictly on outer training fold."""

    feature: str
    low_clip: float
    high_clip: float
    median: float
    scale: float
    non_btc_gated: bool


@dataclass(frozen=True, slots=True)
class PreprocessorSummary:
    """Audit summary of fold-local feature pruning and design matrix geometry."""

    rung: RungName
    pooling_mode: PoolingMode
    raw_feature_count: int
    after_collinearity_count: int
    selected_pooled_features: tuple[str, ...]
    partial_pooling_key_features: tuple[str, ...]
    design_columns: tuple[str, ...]
    dropped_collinear_pairs: tuple[tuple[str, str, float], ...]
    train_min_decision_ms: int
    train_max_decision_ms: int
    condition_number_pooled: float


class FoldLocalPreprocessor:
    """Strictly fold-local winsorization, imputation, RobustScaler, pruning, and partial pooling.

    Fit exclusively on outer training rows [train_start_ms, train_end_exclusive_ms).
    Enforces purge separation when transforming outer validation rows.
    """

    def __init__(
        self,
        *,
        rung: RungName = "A4_CORE",
        pooling_mode: PoolingMode = "partial",
        max_abs_corr: float = COLLINEARITY_ABS_CORR_MAX,
        max_effective_features: int = MAX_EFFECTIVE_FEATURES_P_EFF,
        deviation_scale: float = PARTIAL_POOLING_DEVIATION_SCALE,
    ) -> None:
        if rung not in ABLATION_RUNG_FEATURES:
            raise ValueError(f"Unsupported ablation rung: {rung!r}")
        if pooling_mode not in ("partial", "universal", "unpooled"):
            raise ValueError(f"Unsupported pooling_mode: {pooling_mode!r}")
        self.rung: RungName = rung
        self.pooling_mode: PoolingMode = pooling_mode
        self.max_abs_corr = float(max_abs_corr)
        self.max_effective_features = int(max_effective_features)
        self.deviation_scale = float(deviation_scale)

        self._fitted: bool = False
        self._train_min_ms: int = 0
        self._train_max_ms: int = 0
        self._train_end_exclusive_ms: int = 0
        self._stats: Mapping[str, FittedFeatureStats] = MappingProxyType({})
        self._selected_pooled: tuple[str, ...] = ()
        self._key_features: tuple[str, ...] = ()
        self._design_columns: tuple[str, ...] = ()
        self._dropped_collinear: tuple[tuple[str, str, float], ...] = ()
        self._condition_number_pooled: float = math.nan

    @property
    def summary(self) -> PreprocessorSummary:
        if not self._fitted:
            raise RuntimeError("FoldLocalPreprocessor has not been fitted")
        return PreprocessorSummary(
            rung=self.rung,
            pooling_mode=self.pooling_mode,
            raw_feature_count=len(self._candidate_feature_list()),
            after_collinearity_count=len(self._candidate_feature_list()) - len(self._dropped_collinear),
            selected_pooled_features=self._selected_pooled,
            partial_pooling_key_features=self._key_features,
            design_columns=self._design_columns,
            dropped_collinear_pairs=self._dropped_collinear,
            train_min_decision_ms=self._train_min_ms,
            train_max_decision_ms=self._train_max_ms,
            condition_number_pooled=self._condition_number_pooled,
        )

    def _candidate_feature_list(self) -> tuple[str, ...]:
        base = ABLATION_RUNG_FEATURES[self.rung]
        if self.rung in ("A3", "A4_CORE"):
            return base + A3_MISSINGNESS_INDICATORS
        return base

    def _priority_rank(self, feature: str) -> tuple[int, int]:
        if feature in DOMAIN_PRIORITY_REPRESENTATIVES:
            return (0, DOMAIN_PRIORITY_REPRESENTATIVES.index(feature))
        cands = self._candidate_feature_list()
        return (1, cands.index(feature) if feature in cands else 9999)

    def _extract_raw_matrix(self, df: pd.DataFrame) -> dict[str, np.ndarray]:
        out: dict[str, np.ndarray] = {}
        symbols = df["symbol"].to_numpy()
        is_btc = symbols == "BTCUSDT"

        for feat in ABLATION_RUNG_FEATURES[self.rung]:
            if feat not in df.columns:
                raise CausalLeakageError(f"Required feature missing from panel: {feat!r}")
            vals = df[feat].to_numpy(dtype=np.float64, copy=True)
            vals[~np.isfinite(vals)] = np.nan
            if feat in A4_CROSS_ASSET_4H_NON_BTC_GATED and np.any(np.isfinite(vals[is_btc])):
                raise CausalLeakageError(
                    f"BTCUSDT cross-asset feature {feat!r} contains non-null values; "
                    "structural null contract violated"
                )
            out[feat] = vals

        if self.rung in ("A3", "A4_CORE"):
            for src, ind in zip(
                A3_MISSINGNESS_SOURCE_FEATURES, A3_MISSINGNESS_INDICATORS, strict=True
            ):
                src_vals = out[src]
                out[ind] = (~np.isfinite(src_vals)).astype(np.float64)
        return out

    def fit(
        self,
        train_df: pd.DataFrame,
        *,
        train_end_exclusive_ms: int,
        y_train: np.ndarray | None = None,
    ) -> FoldLocalPreprocessor:
        """Fit strictly on outer training fold rows (< train_end_exclusive_ms)."""
        if train_df.empty:
            raise CausalLeakageError("Cannot fit FoldLocalPreprocessor on empty training fold")

        dec_ms = train_df["decision_ms"].to_numpy(dtype=np.int64)
        if int(dec_ms.max()) >= train_end_exclusive_ms:
            raise CausalLeakageError(
                f"Training fold contains decision_ms={int(dec_ms.max())} >= "
                f"train_end_exclusive_ms={train_end_exclusive_ms}"
            )
        if int(dec_ms.max()) >= CANONICAL_HOLDOUT_CUTOFF_MS:
            raise CausalLeakageError("Training fold touches sealed holdout boundary")

        self._train_min_ms = int(dec_ms.min())
        self._train_max_ms = int(dec_ms.max())
        self._train_end_exclusive_ms = int(train_end_exclusive_ms)

        raw = self._extract_raw_matrix(train_df)
        symbols = train_df["symbol"].to_numpy()
        is_non_btc = symbols != "BTCUSDT"
        q_lo, q_hi = FEATURE_WINSOR_QUANTILES

        stats_map: dict[str, FittedFeatureStats] = {}
        scaled_cols: dict[str, np.ndarray] = {}
        nonzero_variance_features: list[str] = []

        for feat in self._candidate_feature_list():
            arr = raw[feat]
            gated = feat in A4_CROSS_ASSET_4H_NON_BTC_GATED
            if feat in A3_MISSINGNESS_INDICATORS:
                stats_map[feat] = FittedFeatureStats(
                    feature=feat,
                    low_clip=0.0,
                    high_clip=1.0,
                    median=0.0,
                    scale=1.0,
                    non_btc_gated=False,
                )
                scaled = arr.copy()
                scaled_cols[feat] = scaled
                if float(np.nanstd(scaled)) > 1e-12:
                    nonzero_variance_features.append(feat)
                continue

            fit_slice = arr[is_non_btc] if gated else arr
            finite_slice = fit_slice[np.isfinite(fit_slice)]
            if finite_slice.size == 0:
                stats_map[feat] = FittedFeatureStats(
                    feature=feat,
                    low_clip=0.0,
                    high_clip=0.0,
                    median=0.0,
                    scale=1.0,
                    non_btc_gated=gated,
                )
                scaled_cols[feat] = np.zeros(len(train_df), dtype=np.float64)
                continue

            lo = float(np.quantile(finite_slice, q_lo))
            hi = float(np.quantile(finite_slice, q_hi))
            clipped = np.clip(finite_slice, lo, hi)
            med = float(np.median(clipped))
            q25 = float(np.quantile(clipped, 0.25))
            q75 = float(np.quantile(clipped, 0.75))
            iqr = q75 - q25
            std = float(np.std(clipped))
            scale = iqr if iqr > 1e-12 else (std if std > 1e-12 else 1.0)

            st = FittedFeatureStats(
                feature=feat,
                low_clip=lo,
                high_clip=hi,
                median=med,
                scale=scale,
                non_btc_gated=gated,
            )
            stats_map[feat] = st
            scaled = self._apply_single_feature(arr, st, is_non_btc)
            scaled_cols[feat] = scaled
            if float(np.std(scaled)) > 1e-12:
                nonzero_variance_features.append(feat)

        # Step 4a: Deterministic collinearity pruning (|r| > 0.90) on training fold ONLY
        ordered_candidates = sorted(nonzero_variance_features, key=self._priority_rank)
        kept: list[str] = []
        dropped_pairs: list[tuple[str, str, float]] = []

        if ordered_candidates:
            mat = np.column_stack([scaled_cols[c] for c in ordered_candidates])
            corr = np.corrcoef(mat, rowvar=False)
            if corr.ndim == 0:
                corr = np.array([[1.0]])
            kept_indices: list[int] = []
            for i, cand in enumerate(ordered_candidates):
                conflict_pair: tuple[str, float] | None = None
                for k_idx in kept_indices:
                    r_val = float(corr[i, k_idx])
                    if math.isfinite(r_val) and abs(r_val) > self.max_abs_corr:
                        conflict_pair = (ordered_candidates[k_idx], r_val)
                        break
                if conflict_pair is not None:
                    dropped_pairs.append((cand, conflict_pair[0], conflict_pair[1]))
                else:
                    kept_indices.append(i)
                    kept.append(cand)

        # Step 4b: Cap effective pooled features at p_eff <= 14
        if len(kept) > self.max_effective_features:
            if y_train is not None:
                # Supervised training-only L2 stability screen (zero validation access!)
                from sklearn.linear_model import Ridge

                x_kept = np.column_stack([scaled_cols[c] for c in kept])
                y_arr = np.asarray(y_train, dtype=np.float64)
                y_w = np.clip(y_arr, -5.0, 5.0)
                weights = np.full(len(y_w), OVERLAP_SAMPLE_WEIGHT, dtype=np.float64)
                ridge = Ridge(alpha=200.0).fit(x_kept, y_w, sample_weight=weights)
                scores = np.abs(ridge.coef_)
                # Deterministic tie-break by priority rank
                ranked = sorted(
                    range(len(kept)),
                    key=lambda idx: (-float(scores[idx]), self._priority_rank(kept[idx])),
                )
                selected_idx = sorted(ranked[: self.max_effective_features])
                selected = tuple(kept[i] for i in selected_idx)
            else:
                # Outcome-blind deterministic domain-priority cap (zero target usage!)
                selected = tuple(kept[: self.max_effective_features])
        else:
            selected = tuple(kept)

        if not selected:
            raise CausalLeakageError("All candidate features collapsed to zero variance in training fold")

        # Determine partial-pooling key features (up to 6 deterministic representatives in selected)
        key_feats = [f for f in PARTIAL_POOLING_KEY_FEATURES if f in selected]
        for f in selected:
            if len(key_feats) >= 6:
                break
            if f not in key_feats:
                key_feats.append(f)
        key_tuple = tuple(key_feats[:6])

        # Compute condition number on selected pooled training matrix
        x_sel = np.column_stack([scaled_cols[c] for c in selected])
        svals = np.linalg.svd(x_sel, compute_uv=False)
        cond = float(svals[0] / svals[-1]) if svals.size > 0 and svals[-1] > 1e-15 else float("inf")

        self._stats = MappingProxyType(stats_map)
        self._selected_pooled = selected
        self._key_features = key_tuple
        self._dropped_collinear = tuple(dropped_pairs)
        self._condition_number_pooled = cond
        self._design_columns = self._build_design_column_names()
        self._fitted = True
        return self

    def _apply_single_feature(
        self,
        arr: np.ndarray,
        st: FittedFeatureStats,
        is_non_btc: np.ndarray,
    ) -> np.ndarray:
        out = arr.copy()
        if st.non_btc_gated:
            # Structural null on BTCUSDT: strictly gated by 1[s != BTC]
            non_btc_vals = out[is_non_btc]
            missing = ~np.isfinite(non_btc_vals)
            non_btc_vals = np.where(missing, st.median, non_btc_vals)
            non_btc_vals = np.clip(non_btc_vals, st.low_clip, st.high_clip)
            non_btc_vals = (non_btc_vals - st.median) / st.scale
            res = np.zeros(len(arr), dtype=np.float64)
            res[is_non_btc] = non_btc_vals
            return res

        missing = ~np.isfinite(out)
        out = np.where(missing, st.median, out)
        out = np.clip(out, st.low_clip, st.high_clip)
        return (out - st.median) / st.scale

    def _build_design_column_names(self) -> tuple[str, ...]:
        if self.pooling_mode == "universal":
            return self._selected_pooled
        if self.pooling_mode == "partial":
            cols = list(self._selected_pooled)
            for sym in CORE_SYMBOLS:
                for kf in self._key_features:
                    cols.append(f"dev_{sym}__{kf}")
            return tuple(cols)
        # unpooled: symbol-specific interactions across all selected features
        cols = []
        for sym in CORE_SYMBOLS:
            for feat in self._selected_pooled:
                cols.append(f"unpooled_{sym}__{feat}")
        return tuple(cols)

    def transform(
        self,
        df: pd.DataFrame,
        *,
        is_validation: bool = False,
        expected_val_start_ms: int | None = None,
    ) -> np.ndarray:
        """Transform training or validation rows using strictly frozen training-fold stats."""
        if not self._fitted:
            raise RuntimeError("FoldLocalPreprocessor must be fit before transform")
        if df.empty:
            return np.empty((0, len(self._design_columns)), dtype=np.float64)

        dec_ms = df["decision_ms"].to_numpy(dtype=np.int64)
        if int(dec_ms.max()) >= CANONICAL_HOLDOUT_CUTOFF_MS:
            raise CausalLeakageError("Transform input contains row >= holdout_cutoff_ms")

        if is_validation:
            min_val = int(dec_ms.min())
            if min_val < self._train_end_exclusive_ms + PURGE_MS:
                raise CausalLeakageError(
                    f"Validation fold violates 28h purge gap: min_val={min_val} < "
                    f"train_end_exclusive_ms + PURGE_MS ({self._train_end_exclusive_ms + PURGE_MS})"
                )
            if expected_val_start_ms is not None and min_val < expected_val_start_ms:
                raise CausalLeakageError(
                    f"Validation fold contains row before val_start_ms ({expected_val_start_ms})"
                )

        raw = self._extract_raw_matrix(df)
        symbols = df["symbol"].to_numpy()
        is_non_btc = symbols != "BTCUSDT"

        scaled_selected: dict[str, np.ndarray] = {}
        for feat in self._selected_pooled:
            st = self._stats[feat]
            if feat in A3_MISSINGNESS_INDICATORS:
                scaled_selected[feat] = raw[feat].copy()
            else:
                scaled_selected[feat] = self._apply_single_feature(raw[feat], st, is_non_btc)

        if self.pooling_mode == "universal":
            x_mat = np.column_stack([scaled_selected[f] for f in self._selected_pooled])
        elif self.pooling_mode == "partial":
            blocks = [scaled_selected[f] for f in self._selected_pooled]
            for sym in CORE_SYMBOLS:
                ind = (symbols == sym).astype(np.float64) * self.deviation_scale
                for kf in self._key_features:
                    blocks.append(ind * scaled_selected[kf])
            x_mat = np.column_stack(blocks)
        else:
            blocks = []
            for sym in CORE_SYMBOLS:
                ind = (symbols == sym).astype(np.float64)
                for feat in self._selected_pooled:
                    blocks.append(ind * scaled_selected[feat])
            x_mat = np.column_stack(blocks)

        if not np.all(np.isfinite(x_mat)):
            raise CausalLeakageError("Non-finite value produced by FoldLocalPreprocessor.transform")
        return x_mat
