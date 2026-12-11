# `quant_research.ml_research.feasibility` (ML-02A Outcome-Blind Feasibility)

Purely outcome-blind, occupancy-free, zero-trial feasibility scanner and admission contract for
`ML-PILOT-01` (`VOL_COMPRESSION_RELEASE_POOL_V1`), reading strictly from the materialized
DATA04 R2 feature store (`QUANT_ML_FEATURE_STORE_V1`, `v1.1.0`) via `FeatureStoreReader`.

## Key Invariants (Closing ML01 QA Findings M01–M04)

- **Zero Outcomes / Zero Labels / Zero Raw Prices:** Consumes only projected causal feature and
  clock columns from `1h`, `4h`, and `1d` feature-store partitions (`available_ms < 1777593600000`).
  Fails closed if raw OHLCV price or forward-return columns are supplied.
- **M01 (Occupancy-Free Candidate Pool & Causal Clocks):** Candidate generation depends only on
  closed `1h` compression at `t-1`, release & ATR floor at `t`, causal warmup/contiguity, and a
  candidate-anchored `6h` cooldown. Actionable clock is `anchor.available_ms`, higher-frame `4h`/`1d`
  context is backward as-of joined `<= anchor.available_ms`, execution open is
  `ceil(actionable_ms / 300_000) * 300_000`, and events whose `24h` prospective horizon crosses a
  fold or holdout cutoff are excluded purely by timestamp.
- **M02 (Achievable Capacity & Full DoF Budget):** Replaces the impossible `400`-block F1 tree floor
  (F1 theoretical max is `364` post-purge `48h` blocks) with explicit nominal/effective DoF budgets
  (`T1-B >= 160`, `T1-A >= 120`, predeclared conditional `T1-S` `80..119`), assumed-SD MDE
  sensitivity, and distinct prospective asset-specialist diagnostics.
- **M03 (Canonical Half-Open Folds & Non-Double-Counting):** Half-open UTC intervals, `>= 3/5`
  strong validation folds (`>= 15` blocks) and `5/5` non-empty (`>= 5` blocks), global epoch-anchored
  `48h` block union preventing cross-fold double-counting, and zero-count-safe statistics.
- **M04 (Classifier vs Continuous Ridge Contract):** Deterministic Fold-1 training-only switch rule
  (`resolve_estimator_mode`) ensuring Brier Skill Score is diagnostic-only when calibrated
  probabilities are emitted and `NOT_APPLICABLE_CONTINUOUS_RANKER` under continuous Ridge.

## Reproducible CLI Usage

```bash
PYTHONPATH=repo/packages/quant_research/src:repo/packages/quant_core/src:repo/packages/quant_transport/src \
  /usr/bin/python3 -m quant_research.ml_research.feasibility.cli \
  --store-root /root/workspace/quant/data/active/hybrid_ml_features/v2 \
  --output-dir /root/workspace/quant/evidence/PKG-V15-ML02A-BLIND-FEASIBILITY-20261209 \
  --precount-json /root/workspace/quant/evidence/PKG-V15-ML02A-BLIND-FEASIBILITY-20261209/pilot_preregistration_v2_precount.json
```
