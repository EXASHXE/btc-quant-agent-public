> ARCHIVED HISTORICAL DOCUMENT — Folded into docs/architecture/SYSTEM_OVERVIEW.md on 2026-12-17. Not current instructions.

# QUANT — Module Catalog and Goal Coverage

## Current Core Base inventory (Post-R5 & 9-Domain Consolidation)

Directly counted Python source files under `packages/*/src` at `f0e8e9e` (ancestor of current `main` & `origin/main` **`5488078`**; all physical lines including blanks/comments; tests excluded; S9 experimental strategy runtime migrated out in R5 `24bd072`, 9-domain SQLite consolidation landed in `f0e8e9e`; C03 `5488078` added installed advisory-skill resource packaging and rollback preflight hygiene).

| Production package | Source files | Lines | Boundary |
|---|---:|---:|---|
| `quant_transport` | 13 | 3,117 | Public transport, Layer 2 read-only client, Layer 3 offline/fixture trade transport, and domain SQLite helpers |
| `quant_runtime` | 3 | 469 | Version-independent runtime paths, config, and `quantctl` |
| `quant_core` | 44 | 18,236 | Deterministic market admission, frozen B2 (5 SHA-256 locked files), Radar, Guardian, `trade_planner`, and `StrategyProtocol` |
| `quant_agent_bridge` | 54 | 30,433 | V6.11 Feishu cards, Hermes bridge, consolidated outbox/workspace delivery, and offline trade coordinator (frozen during INFRA-2.0 transition) |
| **Total** | **114** | **52,255** | **Minimal four-package production Core Base (`-15,172` lines vs R4 `be3d120`)** |

## Offline research package (`research/foundation`)

Offline `quant_research` is isolated on local `research/foundation` at **`4a9de232`** (zero diff to `main` across `packages/{quant_core,quant_runtime,quant_transport}/src`; Core never imports `quant_research`). It contains:
- `ml_data/`: DATA-03/04 Parquet readers, normalization, causal joins, and causal feature-store derivation.
- `ml_research/`: archived Research 1.0 empirical replay and reference models.
- `v2/`: accepted Research 2.0/2.1 offline platform (`economics.py` Decimal oracle, `feed.py` / `feed_support.py`, `r21_track_a.py`, `r21_track_b.py`, `r21_learner.py`, `r21_eval.py`, `ledger.py`, `metrics.py`).
- `r22/` contains the S1 lifecycle and market projections on `research/foundation`. S2 study adapters and experiments live on separate research branches. See the [Research 2.2 blueprint](../../../project/STRATEGY_RESEARCH_2_2_BLUEPRINT.md) and [S2 work plan](../../../project/S2_HYBRID_ML_PLAN.md) for intended reuse.

## Planned INFRA-2.0 application workspaces (`GATE_G0_OWNER_APPROVED`)

Per [INFRA20_CONTRACTS](../../../architecture/INFRA20_CONTRACTS.md), new web/HTTP/SDK/frontend dependencies live outside `packages/*/src` in standalone `apps/quant_api` (Phase I-1 candidate `b241a22`, pending Neon QA) and `apps/terminal` (Phase I-1 preview candidate `88520e3`, pending Neon QA and integration).

## Historical inventory provenance

Dated RC3, Wave I, Wave II, G0, and v1.3–v1.5.2 intermediate module overlays (2026-12-02 through 2026-12-06) were retired from this active catalog on 2026-12-14 and remain preserved verbatim in immutable Git history at commit `67eb5606a67cd0aba0d0de5b24e0bc297eb5ec46`.
