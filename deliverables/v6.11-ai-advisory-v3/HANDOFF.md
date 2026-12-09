# PKG-V611-AI-ADVISORY-V3-CLOSURE — Stage 1/2 implementation handoff

Lifecycle: STAGE1_AND_STAGE2_IMPLEMENTED_OFFLINE / READY_FOR_INDEPENDENT_QA_INCREMENT.
Overall package remains PARTIAL_ACCEPTANCE_OFFLINE; Stage 3/live-provider release gates remain open.
Executor: GPT-6.2 WEB, direct remote implementation on hyz-laptop.
Production base: c84ca117923b08ffbbbd7d4a3254e4206184cc72
Prior independently reviewed candidate: b90bf9264c3095acdea80ccefe71bab680a78fca
Original implementation commit: 6e338f28fa72a1b873bc9694abef032da8623e1b
Stage 1/2 implementation commit: cf64d2c8d68c71726d1e5eabb520eab7a0724ff0
Kickoff: 8aad90872212425bd65a8cafa174d5ec05d389d3
Branch: feat/v611-ai-advisory-v3
Frozen UI: e7df491
Candidate HEAD is the evidence-seal commit immediately following the Stage 1/2 implementation commit; see final QA handoff / git rev-parse HEAD.

## Completed in this increment

- NB01: replaced broad Unicode numeric-character rejection with scoped Arabic-digit / percent / Chinese-number-with-quantifier detection. Ordinary Chinese words such as 一般、一定、一直、第一、十分、进一步 no longer fail merely because they contain 一; unbound numeric claims such as 三成、两倍、三根K线、百分之十、一半样本 remain rejected.
- NB02: resolved the reported Ruff diagnostics across all touched Python modules and tests. Final targeted Ruff check reports no diagnostics.
- B01: connected the automatic publication observer to the existing production gateway workspace service tick. It polls at a configurable interval (default 15 seconds), but does not invoke a model per candle or per symbol.
- Aggregate triggers: one MARKET review is considered for a new 4H tick, material state/structure/direction/daily-tone/episode changes, or both. It includes the cross-symbol signature and horizon conflict routing. No-op publications are ZERO.
- Durability: publication watermark and optional job admission are committed in one SQLite transaction. Concurrent watermark races, duplicate publications, clock regressions, stale publication, expired work and interrupted RUNNING claims are handled by the existing durable ledger lifecycle.
- Identity: automatic work uses a strict AdvisorySystemPrincipal; it does not synthesize a Feishu user, message or callback.
- Budget/dedup: automatic and manual work share the existing review ledger and daily call cap. Per-symbol cooldown records are shared; a recent manual request suppresses automatic work. Explicit manual intent may override cooldown, but updates the same cooldown rows. Compatible verified results are reused only when the evidence/model/tier/budget/skill/provider fingerprint matches. Concurrent identical work waits on the existing in-flight request rather than invoking twice.
- Stale-config guard: recovered automatic jobs recompute the same input fingerprint before execution; a changed model, tier budget, skill digest or provider causes a fail-closed skip.
- Default-off: example configuration exposes the automatic controls but keeps auto.enabled=false. No live route was switched.

## Verification performed

- Targeted pytest regression suite: 101 passed in 3.47s across V3 contract/automatic pipeline, production route, and existing CLIENT05/CLIENT07 regression modules.
- Ruff: all checks passed for 9 touched Python files.
- py_compile: all touched Python modules/tests passed.
- Example configuration: python -m json.tool passed.
- git diff --check: passed.
- See TEST_RESULTS.txt, QUALITY_EVALUATION.md, STAGE12_EXECUTION.md, and sealed manifests.

## Still open — do not represent as release acceptance

- B02: no genuine provider/model availability probe or authorized live provider run; no provider-side runtime sandbox/isolation proof; no real Feishu original-card PATCH ACK / provider ACK or live revision reconciliation has been executed.
- Product-quality rubric has fixture coverage only. No genuine provider output has been scored; fixture text is not model-quality evidence.
- B03: public_history_4h.json location still needs reconciliation with the Radar integration's authoritative state path during joint integration with PKG-V611-RADAR-PERF-01.
- Full runtime fault-injection and production cutover verification remain outside this increment.
- Automatic review remains disabled by default and was not activated in production.

## Scope / invariants

Only the assigned worktree and branch were changed. No main/live installation/service configuration/deployed credentials were touched. No edits to quant_core, quant_transport, quant_research, Core journal integrity, Radar scheduler, collector hot paths, Frozen B2, HOLDOUT, S9, F2-B or TRADE_MODE. No private-data expansion, strategy mutation, trade, holdout read, real provider spend, deployment, or independent QA acceptance.

## Independent QA request

Please audit the Stage 1/2 delta from b90bf9264c3095acdea80ccefe71bab680a78fca to cf64d2c8d68c71726d1e5eabb520eab7a0724ff0, then verify the final evidence-seal HEAD. Prior PARTIAL_ACCEPTANCE_OFFLINE findings B01/NB01/NB02 are addressed in this increment; B02/B03 remain explicitly open.
