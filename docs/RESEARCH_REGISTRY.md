# Research Registry Policy (v0.3.12)

> Compact snapshot: [CURRENT_CONTEXT](project/CURRENT_CONTEXT.md) · Evidence index: [PROJECT_STATE](project/PROJECT_STATE.md) · Live queue: [ACTIVE_QUEUE](project/ACTIVE_QUEUE.md).

The registry governs research qualification and Runtime eligibility (`configs/research_registry.json`). It is not a project-status register, operational grant, or permission to access Holdout or trade.

## Research 2.2 boundary & immutable trial accounting

The [Research 2.2 charter](project/STRATEGY_RESEARCH_2_2_BLUEPRINT.md) and [active work plan](project/S2_HYBRID_ML_PLAN.md) govern offline strategy research, not machine-readable Runtime eligibility.

- **Immutable legacy ledgers (untouched):** `M_global=34` (R1.0 archived at `2c370ae`), `M_2.0=1` (single-use `F5_B_96H` L2 verification, `L2_FAIL`), `36` discrete + `12` continuous R2.0 explorations, and R2.1 WP4 continuation ledger (`seq 2-313`, `m_delta=0`, closed `NO_NOMINATION / STOP`, `K=0` under `QA-NEON-R21-WP4-DEV-20261213`).
- **Active V2.1 family counter (`M_v21`):** Currently `+4` formally counted DEV families (`V21_B1_FIRST_PULLBACK +1`, `V21_B2_FAILED_BOUNCE +1`, `V21_ML2_LOGISTIC +1`, `V21_ML2_TREE +1`; W1 `ML-1` pre-screen recorded separately; exploratory LLM distillation pilot not yet enrolled in exact DEV replay).
- **Closed identities (no silent retry or retune):** `F5_B_96H`, `H33/H34`, `R21 F1`, `ETH_RECOVERY_V1`, `X4`, `P1` 1D filter, legacy `B1-B4`, `V21_B1`, `V21_B2`, `CTRL_7D_MOM_14T`, `ML-1`, `ML-2`, standalone new-HWM `DD-Throttle`, and hard `FAIL=0` LLM pruning.
- **Data & Runtime boundary:** DEV `[2021-12-01, 2026-05-01)` UTC is exposed; S3 `[2026-05-01, 2026-12-20)` UTC is `EXPOSED_CONSUMED` for P / M1_COMP_BO_Q40 and all derivatives; no retuning, retries or rescue. Orthogonal families retain only the conditional exposure status in frozen protocol §6; fresh post-design forward confirmation is preferred. Other Holdout access remains locked. Offline QA passes never promote a strategy. Runtime registry remains unchanged (`v0.3.12`, `OPPORTUNITY_ONLY`, `0` qualified Direction engines).

## Current machine-readable research state (`v0.3.12`)

| Component | Role | Research status | Runtime eligibility | Reuse |
|---|---|---|---|---|
| `legacy_price_direction_v022` | DIRECTION | REJECTED | BLOCKED | stopped |
| `trend_pullback_opportunity` | OPPORTUNITY | SUPPORTED_MOVEMENT | ANALYSIS_ONLY | movement research only |
| `breakout_retest_opportunity` | OPPORTUNITY | SUPPORTED_MOVEMENT | ANALYSIS_ONLY | movement research only |
| `funding_crowding_direction` | DIRECTION | INCONCLUSIVE | BLOCKED | stopped |
| `xab4h_direction` | DIRECTION | REJECTED | BLOCKED | stopped |
| `range_boll20_2z_mean_reversion` | DIAGNOSTIC | INCONCLUSIVE | ANALYSIS_ONLY | NOT_CANDIDATE |
| `active_direction_engine` | DIRECTION | REJECTED / NONE | BLOCKED | no qualified engine |

Schema `1.0.0`, version `v0.3.12`, qualified Direction count `0`, max Runtime stage `OPPORTUNITY_ONLY`, Final Holdout `SEALED`. Spot-Perpetual taker-flow component is `INCONCLUSIVE/BLOCKED`; H33/H34 falsified.

## F2-B single-use evidence disposition

F2-B has one completed DEV-only single-use blind-count event (`OWNER-AUTH-F2B-SINGLE-USE-20261130T093922Z`, `CTRL-CLOSEOUT-NEON-F2B-20261201`, Sol QA `ACCEPTED_SINGLE_USE_DEV_BLIND_COUNT_EVIDENCE_ONLY`, `BLIND_INSUFFICIENT_POWER / INCONCLUSIVE`). Zero forward outcome prices read, `counts_toward_dsr=0`, `M_global=19` at event (`34` current), no retries or promotion permitted.

## Machine-readable authority & validation

`configs/research_registry.json` is the sole machine-readable eligibility authority for normal Runtime (fail-closed on missing/invalid schema/evidence).

~~~bash
quantctl research-registry validate
quantctl research-registry status
quantctl research-registry show trend_pullback_opportunity
~~~

Normal `QuantService` runs `RUNTIME_GATED`: deterministic TP/BR detection emits `OpportunityEvidence` (never a `Signal`), and legacy signals are rejected with `RESEARCH_REGISTRY_NOT_ACTIONABLE`. Historical research may opt into `LEGACY_RESEARCH_V022` only with `configs/frozen/v0.2.2.toml`.

## Reopening governance & historical provenance

A stopped family (`eligible_for_reuse=false`) can only be reopened under a new mechanism ID with a genuinely independent information source and written rationale (changing thresholds, windows, baskets, or signs is not a new mechanism). `INCONCLUSIVE` never grants Runtime eligibility; Holdout access cannot be opened by a Registry edit. Historical R1.0/R2.0 docs remain at commit `f5f79dfd984e88fb3035360c9da31e4480639e02` (Trial #31 limited price-only `L2_PASS` default-off; Trials #30, #32-#34 closed negative).
