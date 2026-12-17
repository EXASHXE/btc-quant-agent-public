# QUANT — Project State

**Verified checkpoint · 2026-12-17 (UTC+08).** Concise evidence-backed status across Core Base, Infrastructure 2.0, and Strategy Research 2.2. Older play-by-play delivery narratives remain preserved in append-only [DECISION_LOG](DECISION_LOG.md) and Git history (`67eb560`, `f5f79df`, `021016c`).

## 1. Core Base & Production Runtime

- **Engineering `main` & `origin/main`:** `5488078ddfaaa797b5ff3a09b183bf1481be5041` — minimal 4-package Core Base (`114` source files, `52,255` LOC at `f0e8e9e` + C03 offline wheel/rollback hygiene at `5488078`; worker-reported `1,416` passed, `2` skipped). Five SHA-256 frozen B2/clock files intact.
- **Installed production runtime:** `v1.3.0-runtime-f0e8e9e` with **9 consolidated domain SQLite stores** and 16 retired pre-cutover files archived under `archive/data-consolidation-20261211T111406Z/`.
- **Legacy Feishu/Hermes disposition:** **Frozen fallback only — all follow-on Feishu card, V6.11 UI, and Feishu/Hermes advisory development is retired.** Legacy `quant_agent_bridge` will be archived at `archive/infra-1.0-feishu-final` upon Owner-approved INFRA-2.0 Android cutover.

## 2. Infrastructure 2.0 (`GATE_G0_OWNER_APPROVED`)

- **Approved contract:** [INFRA20_CONTRACTS](../architecture/INFRA20_CONTRACTS.md) — pure-stdlib 3-package Core + clean-slate `apps/quant_api` (loopback REST/SSE, `ntfy` OS push, AI Option C-lite, simulation-only `TRADE-02`) + `apps/terminal` (mobile-first Web -> Capacitor Android APK).
- **Phase I-1 API/Push (`b241a22` on `5488078`):** `WORKER_DELIVERED` (40 offline tests reported; no Core write, no deployment). Independent QA open.
- **Phase I-1 Web Terminal (`88520e3` on `5488078`):** `WORKER_DELIVERED` preview-only (21 tests + 8 browser checks reported; fixture data only). Integration with `apps/quant_api` and independent QA open.
- **UI Lab R4.2:** Local mobile/desktop preview refining Daybreak (light) and Ouroboros (dark) themes. Physical Android verification, third-party texture rights, and WP-2 integration remain open.

## 3. Strategy Research 2.2 (`research/foundation` & V1.5)

- **Foundation & Data:** Local `research/foundation` at `254da442` (accepted R2.2 S1 lifecycle kernel + DATA-03/04 qualification over accepted R2.1 `4a9de232`; `94` integrated offline checks). DATA-03 (`904f968d...`) and DATA-04 R2 (`bc2a3cc4...`, `795` Core-3 partitions, `65` causal features) cover exposed DEV `[2021-12-01, 2026-05-01)` UTC; Holdout `>= 2026-05-01 UTC` stays strictly sealed.
- **Closed Pre-V1.5 Negative Results (preserved intact):**
  - R1.0 (`M_global=34`, archived `2c370ae`), R2.0 (`F5_B_96H` L2 failed, `M_2.0=1`), R2.1 WP4 (`NO_NOMINATION / STOP`, `K=0`, continuation ledger `seq 2-313`, `m_delta=0`).
  - R2.2 S2 H3-DEV (`653894c`): ETH Joint Selector lost in all 16 paths (`-7.52%` primary); `ETH_RECOVERY_V1` retired from active tuning.
  - R2.2 V1.4 Round 1 (`08a894b`, `90645c4`, `788bde7`): dual audits closed with `0` nominations; identified `P1-H6-01` penalized-intercept bias and 48H variance collapse, leading to V1.5 adjudication (`PKG-R22-V15-ADJUDICATION`, `PROCEED WITH REVISIONS`).
- **V1.5 P0 Tracks (`ACCEPTED_OFFLINE`, integrated at `feat/r22-v15-p0-integrated @ 7e4ca6d`, 61/61 combined tests, `OOM=0`):**
  - `PATH` (`bcb5be1`, 20/20): retained `1.5x ATR` over equal-risk `2.0x ATR`; carried `M2_CONT_REJ` into `JOINT`.
  - `EXIT` (`9c864ac`, 21/21): published canonical shared `X0` cache (`R22-V15-SHARED-X0-v1`); `X3` led as adaptive exit challenger.
  - `H6R2` (`43ad406`, Neon opposite-family QA, 20/20, `384/384` X0 parity, `1,272` weekly-NAV reconciliations): fixed `P1-H6-01` & `P1-H6R2-01`; `0/54` learned configs passed full screen; all 24 outer `rho=0`; Ridge won `212/216` folds; `CASH` retained.
- **V1.5 Risk Revalidation (`PKG-R22-V15-RISK-REVALIDATION`, `e7880e6`, parent `7e4ca6d` — `VERIFIED_CORROBORATED_SAME_FAMILY`):**
  - AGY-A Hydrogen High; Neon QA reproduced `57 passed, 9 skipped`, Ruff clean, strict `< 2026-05-01 UTC` cache bounds, `0.0%` leverage-cap binding (`min valid ATR_4H%`: BTC `0.407%`, ETH `0.397%`, SOL `1.039%` > `0.333%` cap threshold), `0.0%` capacity clipping, `0` insolvencies, and native lifecycle parity (`0` mismatches; minor advisories `P2-REVAL-01/02`).
  - **Outcome:** **`2.5% NAV / 5.0x`** (`V15_RISK_25_LEV_5`) approved as baseline for `CONT` and `JOINT` (`0` PATH flips; `M1_Q40:X3` #1 across all 3 assets; `CONT` gate 100% preserved; H6R2 `CASH` incumbent).
- **V1.5 Continuation (`PKG-R22-V15-CONT`, `77617c1`, parent `e7880e6` — Neon opposite-family QA `ACCEPTED_OFFLINE`, 0 blockers):**
  - Codex `gpt-6.3-astra` xHigh; Neon QA reproduced `18/18` offline tests, Ruff clean, `6/6` output + `4/4` input SHA-256 hashes, `< 2026-05-01 UTC` bounds (`7,284` origins, `max=1777406400000`), and causal/purge code audit.
  - **Outcome (`2.5%/5x`, `ADVERSE_PROXY`):** **DROP `X4` across all 3 assets** (`ETH -10.6%` vs `X3 +69.3%`, `BTC +10.6%` / LBWO `-3.4%` vs `X3 +33.5%`, `SOL -30.4%` / `0` HOLDs vs `X3 +22.7%`); retain `X3` as sole adaptive exit alongside `X0` and `CASH`.
- **V1.5 Joint Recombination (`PKG-R22-V15-JOINT`, `066ba5b`, parent `77617c1` — Neon opposite-family QA `ACCEPTED_OFFLINE`, 0 `BLOCKING` / 2 `ADVISORY`):**
  - Codex `gpt-6.3-astra` xHigh (`feat/r22-v15-joint-20261217`, 6 disjoint additive files, `+1,741` lines, `manifest` SHA-256 `43a995ef...`). Neon WEB independently reproduced `ruff check` & `ruff format --check` clean, `scripts/qa/run_offline.sh` **35/35 passed in 4.66s**, **12/12 output + 17/17 input SHA-256 hashes** (`0` mismatches), `214` valid `exploration_log.jsonl` records, strict `< 2026-05-01 UTC` bounds on all 6 `.npz` archives (`max_t=1777406400000` OOS / `max_valid_res=1777478700000` X3 cache), `q40_oos_changes=0` across all 3 assets, causal/purge/sign-orientation audit of `s2_v15_joint_{cache,model,eval}.py`, and **10/10 independent L3 recomputations** from saved `.npz` decision tapes (`0.000e+00` diff on `final_nav`, `filled_trades`, `gross_usdt`, `fees_usdt`). Worker reported `868` X3 episode + `18` full L3 native `lifecycle.py` parity checks (`0` mismatches), peak RSS `433.76 MiB`, `OOM=0`.
  - **Verified outcomes (`2.5%/5x`, `ADVERSE_PROXY`, unified `7,284`-origin calendar):** Rule policies cleared V1.5 screen on all 3 assets (`ETH Q40:X0@12H +36.2% / DD 25.1% / LBWO +19.9%` parsimony pick vs `Q40:X3 +69.3% / DD 27.2% / LBWO +45.5%`; `BTC Q40:X3 +33.5% / DD 33.1% / LBWO +13.4%`; `SOL Q40:X3 +22.7% / DD 25.3% / LBWO +8.8%`, `0` SOL mark-gap exposures); neither Native ML nor Hybrid superseded simple rules (`BTC` Hybrid `+35.2%` but LBWO vs `Q40:X3` `-2.3%`; `SOL` M2 Hybrid `+16.2%` on `38` trades noted for `V1.6`). Advisories: (`P2-JOINT-01`) ETH parsimony rule picked `X0@12H` over dominating `Q40:X3` (`+33.1 pp` return, `+43.9 pp` LBWO) — resolve explicitly in `Astra Local` S3 freeze; (`P2-JOINT-02`) `108/120` concurrent drawdown days in 2026 stub (`-14.5%` to `-15.2%`) and repeated DEV exploration require explicit S3 stress & multiplicity control. `CASH` remains incumbent; Holdout and Registry unchanged.

## 4. Invariants & Hard Boundaries

`HOLDOUT=LOCKED (>= 2026-05-01 UTC)` · `B2=FROZEN` · `S9=DEFAULT_OFF` · `F2-B=CLOSED` · `TRADE_MODE=DISABLED` · `TRADE_API_KEY=NOT_CONFIGURED` · `M_global=34` · `M_2.0=1` · `RESEARCH_REGISTRY=v0.3.12 (OPPORTUNITY_ONLY)`.

Evidence labels (`DIRECTLY_INSPECTED`, `REPRODUCED_OFFLINE`, `WORKER_DELIVERED`, `VERIFIED_CORROBORATED_SAME_FAMILY`, `ACCEPTED_OFFLINE`, `NOT_VERIFIED`) are never blended. See [OPERATING_CONTRACT](../governance/OPERATING_CONTRACT.md) for the four Owner-gated boundaries.
