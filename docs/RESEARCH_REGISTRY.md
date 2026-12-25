# Research Registry Policy (`v0.3.12`)

> Snapshot: [CURRENT_CONTEXT](project/CURRENT_CONTEXT.md) · Evidence index: [PROJECT_STATE](project/PROJECT_STATE.md) · Live queue: [ACTIVE_QUEUE](project/ACTIVE_QUEUE.md).

`configs/research_registry.json` is the sole machine-readable authority for Runtime strategy eligibility (fail-closed on missing or invalid schema/evidence). It is not a project status log, operational grant, or permission to open Holdout or trade.

## Immutable trial accounting & data boundaries

Active offline research is governed by [STEP42_POST_R1_RESEARCH_PLAN](project/STEP42_POST_R1_RESEARCH_PLAN.md).

- **Immutable historical ledgers (untouched):** `M_global=34` (R1.0 archived at `2c370ae`), `M_2.0=1` (`F5_B_96H`, `L2_FAIL`), `36` discrete + `12` continuous R2.0 runs, R2.1 WP4 (`seq 2-313`, `m_delta=0`, `K=0` closed `NO_NOMINATION`), `M_v21=16/18` (`4` W1/W2 + `6` B-ALPHA + `2` L3-RULE-C2 + `4` D20-NONAI-SCREEN), and `ABC=137` (consumed DEV hourly fast-eval).
- **Closed identities (no silent retry or retune):** `F5_B_96H`, `H33/H34`, `R21 F1`, `ETH_RECOVERY_V1`, `X4`, `P1` 1D filter, legacy `B1-B4`, `V21_B1/B2`, `CTRL_7D_MOM_14T`, `ML-1`, `ML-2`, standalone new-HWM `DD-Throttle`, hard `FAIL=0` LLM pruning, Gate A LLM exit, `k0` same-bar maker fills, `R2.2 P / M1_COMP_BO_Q40` (S3 `DEFER`), `Step 4 C3_T28`, `R2-B` (`0/4`), `ABC_A2_TOP8_7_14D`, and `S4_FAM12_C3_T26`.
- **Data & promotion boundary:** Active DEV `[2021-12-01, 2026-04-01)` UTC is consumed (`>= 2026-05-01 UTC` Holdout locked; S3 `[2026-05-01, 2026-12-20)` UTC is `EXPOSED_CONSUMED` for `R2.2 P` and its derivatives). Astra QA (`QA-STAGE-CLOSEOUT-ASTRA-20261225`) admitted `SP2_DEFENSIVE_RB5_R1B_3M` and `SP2_BALANCED_RB5_R1B_3M` solely for isolated `$5k DEV J3` export preparation — offline passes never modify Registry eligibility.

## Current machine-readable state (`v0.3.12`)

| Component | Role | Research status | Runtime eligibility | Reuse |
|---|---|---|---|---|
| `legacy_price_direction_v022` | DIRECTION | REJECTED | BLOCKED | stopped |
| `trend_pullback_opportunity` | OPPORTUNITY | SUPPORTED_MOVEMENT | ANALYSIS_ONLY | movement research only |
| `breakout_retest_opportunity` | OPPORTUNITY | SUPPORTED_MOVEMENT | ANALYSIS_ONLY | movement research only |
| `funding_crowding_direction` | DIRECTION | INCONCLUSIVE | BLOCKED | stopped |
| `xab4h_direction` | DIRECTION | REJECTED | BLOCKED | stopped |
| `range_boll20_2z_mean_reversion` | DIAGNOSTIC | INCONCLUSIVE | ANALYSIS_ONLY | NOT_CANDIDATE |
| `active_direction_engine` | DIRECTION | REJECTED / NONE | BLOCKED | no qualified engine |

Schema `1.0.0`, version `v0.3.12`, qualified Direction count `0`, max Runtime stage `OPPORTUNITY_ONLY`, Final Holdout `SEALED`. Spot-Perpetual taker-flow is `INCONCLUSIVE/BLOCKED`; `H33/H34` falsified.

## F2-B disposition, CLI validation & reopening rule

- **F2-B:** One completed DEV-only single-use blind-count event (`OWNER-AUTH-F2B-SINGLE-USE-20261130T093922Z`, `BLIND_INSUFFICIENT_POWER / INCONCLUSIVE`, `counts_toward_dsr=0`, zero forward prices read, no retries/promotion).
- **Normal Runtime (`RUNTIME_GATED`):** Deterministic TP/BR emits `OpportunityEvidence` (never `Signal`); legacy signals fail with `RESEARCH_REGISTRY_NOT_ACTIONABLE`. Historical opt-in `LEGACY_RESEARCH_V022` requires `configs/frozen/v0.2.2.toml`.
  ```bash
  quantctl research-registry validate
  quantctl research-registry status
  quantctl research-registry show trend_pullback_opportunity
  ```
- **Reopening rule:** A stopped family (`eligible_for_reuse=false`) reopens only under a new mechanism ID with a genuinely independent information source and written rationale (parameter, window, basket, or sign changes do not qualify). `INCONCLUSIVE` never grants Runtime eligibility; historical R1.0/R2.0 docs remain at `f5f79dfd984e88fb3035360c9da31e4480639e02`.
