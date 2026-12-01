> ARCHIVED HISTORICAL DOCUMENT — Retained for provenance and durable technical context only. It is not current project status, policy, task ownership, dispatch authority, or execution authorization. Use the canonical documents under `docs/` for current decisions.

# R7 Owner Decision — Alpha-First Exploratory Historical Research (Historical)

> **Superseded by the R8-8 current state (2026-10-22):** This document preserves the R7 Owner direction and its original limits. Its former first-real-PnL priority is no longer the active queue: R8-7 has completed negative, and the next prepared task is metadata-only source feasibility. See [current roadmap](V0.6_PROJECT_STATUS_AND_ROADMAP.md), [R8 results](V065_R8_ARGON_RESEARCH_RESULTS_20261022.md), and [source-feasibility plan](V065_NEXT_GATE_LIQUIDATION_FLOW_SOURCE_FEASIBILITY_PLAN_20261022.md). This historical directive does not grant source admission or protected-outcome access.

## R7-T — Temporary Owner Priority Override (2026-10-21)

This temporary instruction supersedes any wording in this plan that would cause routine personal exploratory research to wait on repeated general scope approvals, full governance reviews, broad security reviews, or a standing multi-agent audit chain.

- **Primary objective:** obtain the first reproducible exploratory BTC historical trade ledger and modeled net-PnL report, then compare a maximum of two materially different candidate mechanisms.
- **Execution:** Controller B dispatches and coordinates directly; Codex implements the runnable path; Gemini/Agy researches hypotheses and interprets results. Independent audit is requested only for a concrete dispute about data leakage, a consequential scientific claim, or a defect that would invalidate results.
- **Minimum result-validity checks only:** data files are readable and stable; timestamps/features are causal; trade/exit/funding semantics are explicit; costs are included or labeled missing; results are reproducible. Do not turn these into a new governance framework.
- **Process to defer:** repeated generic approvals, exhaustive legacy partition archaeology, routine security/compliance writeups, broad unrelated CI cleanup, extensive role-document rewrites, and repeated checks of unchanged code.
- **Still prohibited:** protected/private outcome-panel reads; public commits of raw/private research data; account/funds operations or real trading. These are concise boundaries, not reasons to stop unrelated research.
- **If blocked:** report one concrete blocker and continue on the closest useful runnable path. Do not leave all work idle while seeking another general approval.
- **Fact at the R7 checkpoint:** PR #10 was merged, but `exploratory_retrospective_v1.runner.execute` was still synthetic-only. The planned next deliverable at that checkpoint was a real-public-raw exploratory trade ledger and modeled economics. The current R8 gate above supersedes this former priority.

**Date:** 2026-10-21. **Owner directive:** Explicit owner approval in the project conversation to merge PR #10 and prioritize actual strategy research over repeated governance-only work. The message is a governance direction, **not** a cryptographic attestation for specific source manifests or a blanket grant over private outcome data.

**Executable main, remotely verified after PR #10 merge:** `v0.6.5@40c70c740f352d1b444decb75276196d17a72dd2`. PR #10 merged: https://github.com/EXASHXE/btc-quant-agent-public/pull/10 . Eight new files only, old research code unchanged. New package `exploratory_retrospective_v1` remains **synthetic-only and disabled for real execution**. Its `runner.execute` always rejects real work, artificial self-check uses `/tmp` only. Do not misstate merged as activated.

## A. Owner admission and delegation

**OWNER_APPROVED:**
1. The isolated, inert PR #10 scaffold is accepted into executable main.
2. Controller B may commission and directly accept narrowly scoped engineering for a new, independently isolated, explicitly exploratory real-public-raw-data research adapter and small historical exploratory backtest. Routine changes do not require a five-agent review loop.
3. Controller B may authorize feature-only studies and bounded exploratory derived outcomes from **explicitly allowlisted, hash-verified, independently source/rights-qualified public raw market files** after the new admission implementation and acceptance tests pass. No repeat generic Owner consent for each fixed-scope exploratory trial is required. Controller must record the **actual** task-specific authority/manifest source, dates and acceptance in a durable trusted record. This human directive alone is not that machine-attested record.
4. Use initially Binance USD-M raw public BTCUSDT perpetual sources from the existing BLINE-R2 object archive, with ETHUSDT, BNBUSDT and XRPUSDT only after independent exact-source admission. Exploratory horizon 4–24h, historical date windows bounded individually in each registered experiment and no later than 2026-10-20 UTC. Use **no private/protected dataset paths**, and never classify calendar overlap as a clean holdout.

**NOT APPROVED:** Opening protected A-line/H39/H40/H41/Forward/Final/OOS files; reusing existing protected outcome panels; modifying existing P3 and synthetic routes; source permission inferred solely from a filename; receiver-PIT promoted from event timestamps; confirmation/Alpha promotion; TESTNET/LIVE; actual trades or funds operations; unbounded data acquisition; publishing raw data/private receipts to public Git; circumventing existing source rights or source terms.

**Mode interpretation:** `EXPLORATORY_RETROSPECTIVE_NO_HOLDOUT_CLAIM` permits newly derived **exploratory** 4–24h returns from accepted public raw prices, not existing protected outcome labels. Every output must say `UNKNOWN_OR_POSSIBLE_OVERLAP` and `SELECTION_CONTAMINATED_OR_UNKNOWN`, with source/PIT/cost limitations retained. Never call this formal P3, independent OOS, prospective, verified Alpha or deployable profit.

**Technical readiness is still a gate:** The merged PR #10 is a structural test scaffold with no real adapter, evaluator, source rights/authenticator or durable acceptance store. Neither this document nor the owner's direction activates those nonexistent capabilities. Real exploratory calculations may start only after isolated implementation + focused negative tests + actual per-experiment allowlist/source/rights/integrity checks. If those do not pass, report one exact blocker and proceed on source-compatible feature/synthetic work, rather than bypassing gates.

## B. Non-regression of earlier research

- PR #10 is an additive eight-file merge. Original P1/R1–R5 algorithms, data loaders, grants, cost models, research artifact files and protected routes were not changed in the merge. Prior result hashes and terminal decisions remain intact and comparable by their frozen registrations.
- The existing terminals remain `R5_INCONCLUSIVE_P1_COMPARATOR_UNAVAILABLE`, `P1_BUNDLE_UNAVAILABLE_AFTER_BOUNDED_CHECK`, `NATIVE_RATIO_2022_PUBLISHER_GAP`, `PORTFOLIO_FREQUENCY_IMPROVED_FEATURE_ONLY`. The old real outcome / formal P3 gate remains held.
- Future use of older calendar intervals can create **selection/validation contamination** for new strategy claims. Treat earlier retrospective records as exploratory if their independent-holdout history is unauthenticated. Separate confirmatory evidence later must use a genuinely appropriate independent/prospective route after candidate/protocol freeze.
- PR #10 targeted lint passed per executor receipt (92/92 local synthetic pytest, local focused Ruff); remote GitHub CI failed on 113 repo-wide Ruff findings **already present on the parent base SHA**, and skipped tests downstream. Do not label remote CI PASS or repair unrelated baseline debt merely for this research PR. If future CI is required, report baseline-vs-delta explicitly.

## C. Fast track to strategy discovery, not another governance loop

**P0 Task A — Isolated exploratory real-raw research bridge (Codex):**
- Start from merged `v0.6.5` SHA; preserve dirty local checkout; use isolated branch/worktree. Keep `exploratory_retrospective_v1` synthetic interface and legacy Owner/P3 gates unchanged. Implement a **new** real exploratory package/schema/CLI and per-experiment registration/acceptance whose trust store has genuine provenance, durable acceptance and exact path/hash/rights identities. No automatic promotion or generic runtime `enabled=True` bypass.
- Only permit allowlisted public raw Binance BTCUSDT USD-M spot/perpetual/funding/mark as supported by registered source identities; verify actual field/source/time semantics and terms. No protected roots, no broad recursive directory scans and no private outcome panel. Validate first-known/PIT or explicitly mark unknown without future data in feature construction. Use causal next-eligible-entry convention and deterministic handling of missing bars/funding.
- Derive newly computed exploratory trade outcomes and **separate** modeled fees/slippage/funding assumptions with clearly incomplete real-fill status. Preserve exact source and registration hashes. Enforce no protected labels/materializations and no live account/actions; reject attempts to claim holdout-clean or promote to P3/LIVE. Limit initial trial to at most two mechanisms and predeclared primary exits; never over-expand to multiple model families while the bridge is unproven.
- Test synthetic input fixtures and bounded public-raw integration only after actual admission; require focused security/path tests, time leakage tests, costs, source mutation and permission tests. Keep output and private test receipts outside public Git.
- Delivery: first end-to-end, hash-bound, **EXPLORATORY_ONLY** BTC report with actual trades and gross/net modeled outcomes on accepted raw data; else a precise `SOURCE_OR_ADAPTER_BLOCKED` with next unblock action. No Alpha claims.

**P0 Task B — Strategy mechanism selection (Agy/Gemini or Codex, independent analytical task):**
- Pre-register at most **two substantially distinct mechanisms** once source coverage is checked: (1) continuous X/XZ-style position-overhang with native ratio only where truly available, falling back to an independent X-only model outside native ratio coverage; (2) continuous funding/basis/order-flow conditional mechanism with its own exact source identity and causal availability. Treat `TLOB=X AND Z` as a comparator/filter, not a claim of new independent trigger timestamps. The final actual candidate set may be zero if sources fail.
- Use chronological walk-forward / nonoverlapping event clusters, train-only normalization, modeled roundtrip fees, sensitivity to slippage and actual funding settlement when admitted, winner/loser means, win rate, payoff ratio, Profit Factor, net per-trade expectancy, drawdown, turnover and year/regime concentration. Show X baseline versus candidate on *matched eligible origins*, plus the separate full X population.
- After BTC end-to-end passes, evaluate ETH/BNB/XRP for incremental **portfolio** candidate opportunities and net utility; retain symbol-specific funding/costs and cross-symbol exposure clusters. The former every-48h target is a **soft portfolio-level product objective**, not an Alpha acceptance or exclusion hard gate; let scientific evidence decide frequency.
- Do not endlessly tune static boolean thresholds, retrofit hypotheses after reading outcomes, or represent recycled historical windows as untouched holdouts. Register additional trials as exploratory with transparent selection history. Confirmatory claims require later independent/prospective validation.

## D. Lean gates and stop conditions

Only four operational checkpoints for exploratory work:
1. `SOURCE`: exact permitted native raw files, manifest hashes, rights and bounded read-only paths.
2. `REPRODUCIBILITY`: immutable registration/accepted scope, causal timestamps, stable measured trade ledger.
3. `ECONOMICS`: explicit baseline/stress modeled execution and funding, missingness, non-overlapping events, no complete-fill claim.
4. `SCIENTIFIC HONESTY`: exploratory/contaminated/unknown holdout, no P3/Alpha/LIVE promotion, freeze candidates before future confirmation.

Controller may directly accept routine focused tests and initiate subsequent within-scope trials without asking Owner for repeated broad research approval. **Stop and request a specific new Owner decision only for scope expansion, protected-data access, revised legacy/P3 gate, material source rights uncertainty, or production trading.**

**Owner-visible first response:** Chinese concise dashboard; clearly state PR #10 MERGED BUT REAL MODE NOT ACTIVE; at most two compact task cards with one Copy prompt button each (full English prompt hidden), and the earliest possible path to first real exploratory BTC net-PnL receipt. Do not claim execution or job dispatch without a job receipt.

**Hard holds unchanged:** `P3_ACCESS_SCOPE_HOLD`, `SOURCE_NOT_ADMITTED` where actual source is not authenticated, `PIT_UNKNOWN`, `COST_INCOMPLETE`, `COST_UNVALIDATED_REAL_FILL`, `NO_ALPHA_ESTABLISHED`, `G2_ALPHA_NO_GO`, `G4_TESTNET_NO_GO`, `LIVE_NO_GO`, `REAL_FUNDS_WRITE_NONE`.
