# Research Registry Policy (v0.3.12)

> Compact startup status: [CURRENT_CONTEXT](project/CURRENT_CONTEXT.md). Detailed project status: [PROJECT_STATE](project/PROJECT_STATE.md). Current research eligibility is governed by this policy and the machine-readable registry. Current task ownership is in [ACTIVE_QUEUE](project/ACTIVE_QUEUE.md).

The registry governs research qualification and Runtime eligibility. It is not a project-status register, operational grant, execution protocol, or permission to access DEV/Holdout or trade.

## Research 2.0 transition boundary

The Owner-finalized [Research 2.0 charter](project/STRATEGY_RESEARCH_2_0_CHARTER.md) (`CHARTER-QUANT-RESEARCH-2.0-FINAL`) is not a machine-readable registry amendment. Research 1.0 ledgers (`M_global=34`, Trials #30–#34) and legacy code (`archive/research-1.0-v1.5-final`) remain preserved read-only; Research 2.0 initializes an independent zero-debt JSONL ledger (`M_2.0 = 0`) with a read-only pointer to `M_global=34` and honest L1 exposure disclosure. Holdout from `2026-05-01 UTC` remains locked; no new trial or runtime promotion is granted. Engineering `main` does not contain `quant_research`; the existing machine-readable `configs/research_registry.json` (`v0.3.12`, `OPPORTUNITY_ONLY`) remains the sole qualification authority.

The [locked Research 2.0 blueprint V1.3 FULL](project/STRATEGY_RESEARCH_2_0_BLUEPRINT.md) supersedes earlier planning overlays for prospective work. ML-01 through ML-03 remain Research 1.0 history (architecture and Trials #33/#34); ML-04 through ML-06 are prospective Research 2.0 work, not eligible engines. Phase 0 is measurement engineering. Accepted Wave 2 L1 discovery nominated only `F5_B_96H` (T1, `aab02df`) for a separately authorized L2 test; no Track B pairing passed. T2 (`1e69284` + `f469445`) remains exploratory only. Accepted T3 Stage 1 (`9300f5f`) froze the nominee and verified a blind audit; no outcome-bearing LINK verification has run and `M_2.0 = 0`. Use the sealed Research 2.0 ledger for increments. No Research 2.0 engine is qualified or promoted.

## Current research state

| Component | Role | Research status | Runtime eligibility | Reuse |
|---|---|---|---|---|
| legacy_price_direction_v022 | DIRECTION | REJECTED | BLOCKED | stopped |
| trend_pullback_opportunity | OPPORTUNITY | SUPPORTED_MOVEMENT | ANALYSIS_ONLY | movement research only |
| breakout_retest_opportunity | OPPORTUNITY | SUPPORTED_MOVEMENT | ANALYSIS_ONLY | movement research only |
| funding_crowding_direction | DIRECTION | INCONCLUSIVE | BLOCKED | stopped |
| xab4h_direction | DIRECTION | REJECTED | BLOCKED | stopped |
| range_boll20_2z_mean_reversion | DIAGNOSTIC | INCONCLUSIVE | ANALYSIS_ONLY | NOT_CANDIDATE |
| active_direction_engine | DIRECTION | REJECTED / NONE | BLOCKED | no qualified engine |

Registry schema is 1.0.0, registry version is v0.3.12, qualified Direction count is 0, maximum Runtime stage is OPPORTUNITY_ONLY, and Final Holdout is SEALED. The v0.3.12 Spot–Perpetual taker-flow component is INCONCLUSIVE/BLOCKED; H33 and H34 were falsified.

## F2-B single-use evidence disposition

F2-B has one completed DEV-only single-use blind-count event. Owner confirmation of OWNER-AUTH-F2B-SINGLE-USE-20261130T093922Z was recorded at 2026-12-01T03:29:55Z, and Neon issued CTRL-CLOSEOUT-NEON-F2B-20261201 at 03:30:00Z. The scope is closed as evidence-only.

- Sol QA disposition: ACCEPTED_SINGLE_USE_DEV_BLIND_COUNT_EVIDENCE_ONLY.
- Scientific interpretation: BLIND_INSUFFICIENT_POWER / INCONCLUSIVE.
- One DEV_ONLY invocation; zero retries.
- Zero forward outcome prices read; zero forward outcomes materialized.
- counts_toward_dsr=0; M_global=19; DSR increment=0.
- No candidate promoted; no additional invocation permitted; Holdout remains locked.

B03-ISSUE was binding/issuance-only and did not independently authorize the F2-B execution. The Owner confirmation and Neon closeout resolve the prior authority reconciliation question for this single event only. They do not grant a new trial, DSR increment, strategy promotion, or Holdout access.

## Machine-readable authority

configs/research_registry.json is the sole machine-readable source of research qualification for normal Runtime. Missing files, parse failures, unknown components, invalid schema, or missing evidence fail closed.

## Validation and use

~~~bash
quantctl research-registry validate
quantctl research-registry status
quantctl research-registry show trend_pullback_opportunity
~~~

The validator enforces unique IDs, exact fields, enum values, existing evidence, a sealed Holdout, non-actionability of rejected components, separation of movement and Direction claims, and VALIDATED_FORWARD for LIVE_ELIGIBLE.

Normal QuantService uses RUNTIME_GATED. A deterministic TP/BR detection is looked up before the rejected multifactor Direction and risk chain. Its output is an OpportunityEvidence, never a Signal; legacy_pattern_side remains non-actionable metadata. Existing legacy signals are rechecked by Execution before market refresh or risk calculation and are rejected with RESEARCH_REGISTRY_NOT_ACTIONABLE.

Historical research may opt into LEGACY_RESEARCH_V022 only with configs/frozen/v0.2.2.toml. There is no automatic fallback.

## Reopening governance

A stopped family has eligible_for_reuse=false. Reopening requires a new mechanism ID, a genuinely independent information source, and a written rationale. Changing thresholds, windows, baskets, or signs is not a new mechanism. INCONCLUSIVE never grants Runtime eligibility. Final Holdout access remains separately governed and cannot be opened by a Registry edit.

## Historical research record

### 2026-10-22 — R8-8 loss diagnosis and Argon engineering

R8-7 is a negative fixed-8h X-only modeled reference: 545 events, ex-funding PnL -11,802.83 USDT and PF 0.719. R8-8 reconciled only the existing ledger and selected forced-liquidation flow exhaustion for future source-feasibility work; no new outcomes were read. R8-A/B/C/D completed synthetic engineering (48/82/76/43 tests respectively), but remained unmerged and provided no Alpha evidence. Funding-inclusive R8-7 net and R8-D real joint-feature coverage remain unknown. The metadata-only source-feasibility task was PREPARED_NOT_DISPATCHED; its historical prompt is not current execution authority.

H33 and H34 were falsified. Historical synthetic results, test counts, and source-feasibility proposals must not be treated as new trials, empirical outcomes, promotion evidence, or permission to access Holdout.

## Wave II shadow design boundary (2026-12-02)

The three G0 shadow strategies remain engineering SHADOW_ONLY observations, not registry-qualified Direction engines. G4 design ACCEPTED_DESIGN_ONLY; 104-week six-test Study 1 remains unchanged and unenrolled. Require approved immutable protocol, causal tape, exact strategy identities and ledger reservation before any empirical run. No registry change, M_global=19, DSR increment=0, F2-B closed, HOLDOUT=LOCKED. See [PROJECT_STATE](project/PROJECT_STATE.md).

## v1.3 research planning overlay (no registry mutation)

Joint architecture review QA-RECEIPT-NEON-PROPOSAL-G4R-V2-20261202 preserves existing G4 Study 1 (three intraday shadow arms vs Frozen B2) as design-only until approved enrollment. Separate Study 2 for multi-horizon discovery requires a distinct immutable manifest, independent partitions, at least 120h purge/embargo and execution delay, compatible risk/cost and horizon comparisons, and explicit trial accounting. No outcome-selected expansion of the existing cohort.

Track 1 ENGINEERING_QUALIFIED / UNVALIDATED is not a research promotion. Track 3 R2 f0561a5 delivers a BAR_MODELED_REPLAY research tool (Worker-reported 123 tests; independent QA pending), not observed-cost qualification. SCI-01 is authorized for mechanism audit and experiment proposals only, without accessing real research data or running backtests. Keep F2-B closed, M_global=19, DSR increment=0, HOLDOUT=LOCKED. No machine-readable registry change or new empirical trial is authorized.

## SCI-01 and EXP-0 checkpoint

SCI-01 ACCEPTED_DESIGN_ONLY per recorded Sol acceptance reference; EXP-0 design and live public funnel report delivered, independent Neon review pending. Proposed Study 2 eight slots/15 Holm tests and separate fixed calendar are not finalized or enrolled. Require source/runner trust, precise partitions, common geometry/cost equivalence, outcome-free coverage separate from blinded fills, predeclared power and ledger accounting. No outcome access or trial is authorized by this checkpoint. Track 3 bar replay integrated offline, not observed-cost evidence. Preserve Study 1, F2-B closure, M_global=19, DSR increment=0, HOLDOUT=LOCKED.

## EXP-0 and EXP0A engineering checkpoint

Signed admission, VerifiedTape, exit-contract and causal/blinded funnel implementation 7c0496f is isolated, then imported into afbf62d9 (full qualification HOLD). EXP0A afb55ac1 is synthetic-only adapter prep, final 15 passing targeted cases, independent Neon QA pending. No authoritative DEV projection, trusted production keys, real source receipt certification, actual Study 2 enrollment or Part B execution is established. Keep unsupported inputs explicitly unavailable; never treat them as zero returns or no signal. Study 1 unchanged; new trial reservations and actual outcomes require separate Owner approval. M_global=19, DSR increment=0, HOLDOUT=LOCKED, F2-B=CLOSED; no machine registry mutation.

## SCI-02 Round 1 authorization boundary

Three sealed tasks cite science-first convergence: A/C synthetic-only, B report-only. Study 2 proposal must reconcile fixed eight slots/15 Holm tests, +0.05R/+0.02R margins versus +0.20R/+0.17R alternatives, variance-scaled n_eff=562 at SD=1R, exact native 96h vs 48h/120h controlled horizon, complete-fill/valid-pair floors and fold activity. These are design inputs, not a final locked protocol or empirical findings. Preserve Study 1 and Sweep EXP-3 identity unless pre-outcome approved amendment. Gate R3 +3 original EXP-1 arms is conditional on separately authorized enrollment and actual ledger reconciliation; M_global=19, DSR increment=0 unchanged. No real DEV/holdout access, outcome tuning or registry mutation authorized by Round 1.

## v1.4 three-wave trial-accounting and qualification boundary (2026-12-03)

The three-wave plan is recorded in [V14_THREE_WAVE_STRATEGY_EXECUTION_PLAN_20261203](archive/legacy/project/V14_THREE_WAVE_STRATEGY_EXECUTION_PLAN_20261203.md). This section is a policy synchronization only; it does not mutate the machine-readable registry, create a trial, or change Runtime eligibility.

- W1-B proposes `QUANT_RESEARCH_GLOBAL_TRIAL_LEDGER_V2` with duplicate prevention, atomic reservation and `M_global=19` as the starting baseline. Preserve original addendum `567aa5d1` as immutable; `SCI02B_CONVERGENCE_ADDENDUM_R2.md` is append-only and must bind A3/A4/A6/A7 plus the two EXP-1 envelopes.
- The global trial ledger V2 is distinct from `configs/research_registry.json`, which remains the sole machine-readable research qualification authority for normal Runtime. Do not conflate trial accounting with candidate eligibility or silently mutate the Runtime registry.
- W1-A A3 `PURE_RANGE` / `DRIFTING_RANGE` must match the exact A3 definition preregistered in W1-B R2. Implementation and protocol must share one versioned definition.
- W2-A Gate R1/R2 is an outcome-blind public-DEV feasibility audit: zero return/outcome price reads, zero trial consumption, `M_global=19` unchanged, and no Holdout access. A single pre-outcome RH-1 structural switch rerun is permitted only if swing starvation is demonstrated and the sealed contract allows it; otherwise stop `INCONCLUSIVE`.
- W3-A Gate R3 is a distinct EXP-1 Stage 2A enrollment, not an F2-B rerun. It requires W2-A feasibility and separate Owner authorization. Only after successful atomic reservation of `S2-EXP1-S01..S03` may `M_global` move from 19 to 22.
- W3-A must bind `EXP1_NATIVE_96H` and `EXP1_CONTROLLED_120H` to the accepted R2 protocol and `SignedExp1Replay` independent signature domain. Report `BAR_MODELED_REPLAY` as modeled replay, not observed execution-cost proof.
- The W3-A plan describes a four-branch decision matrix but currently names only `NO_STRATEGY_CHANGE`, `SHADOW_ONLY_RETENTION_ONLY`, and `SHADOW_ONLY` (maximum positive disposition). The fourth branch is unresolved and must be defined before Gate R3; do not infer it.

Current state remains `M_global=19`, DSR increment `0`, F2-B closed, and `HOLDOUT=LOCKED`. No new candidate is qualified, no trial is enrolled, and no strategy is Runtime-eligible by this planning update. Synthetic tests, feasibility counts, modeled replay, and protocol completion do not authorize promotion.

## W1.5 / W2 Stage 0 registry checkpoint

Verified original SCI-02B seal 567aa5d1 (5/5) and R2 addendum 17640268. Exact four decision branches: EMERGENCY_AB_PREEMPTION, NO_STRATEGY_CHANGE, SHADOW_ONLY_RETENTION_ONLY, MINIMAL_SHADOW_IMPLEMENTATION_STAGE2B_PREP. W1-B 0dfd693 ledger V2 storage revision 3 rejects duplicate/replacement and forged slot/horizon/envelope bindings. RESERVED raises reserved_upper_bound only; global_trial_count increments on counted ACCESS_GRANTED/COMPLETED states. An authorized three-slot reservation raises the upper bound to 22; the actual count reaches 22 only after all three access transitions. No new trial in the initial W2-A Stage 0 HOLD; report records both counts 19, outcome_prices_read=0, DSR increment=0. No R1/R2 outcome or feasibility conclusion. Fresh grant after W1.5B QA; no Holdout or registry promotion.

## v1.5 research eligibility checkpoint

R2 independent decision INCONCLUSIVE / NO_STRATEGY_CHANGE closes v1.4 science; no original R3 access. SCI-03 Phase A accepted with amendments, H1-H4 remain hypotheses, no release-ready candidate. Track A d7c84dc synthetic foundation delivered: A1 adverse funding stress scaling, Tier 3 all-taker, marked daily equity and dependence-aware DSR; SCI-EXIT-01/03 helpers; A2 causal funding and OI unit fixes. One historical replay pin was deselected after recorded failure; independent Neon review pending. Track B 26ad71b V3-Core passive candidate, no economic qualification. SCI-EXIT-02 adaptive exits remains proposal; historical selected diagnostic is exploratory, not independent alpha or validation data. H1 reduced two-arm family requires accepted A1 and versioned preregistration plus Owner grant; H2/H3/H4 and exit comparisons require appropriate scope/ledger before outcomes. Preserve reservation vs counted access distinction, M_global=19 and DSR_INCREMENT=0 as last accepted/reported, Holdout locked, F2-B closed. No registry mutation or empirical trial by this update.

## Current v1.5 H1 accounting and qualification (2026-12-05; supersedes earlier snapshots)

The sealed Neon receipt QA-RECEIPT-NEON-PKG-V15-H1-S01-GATE-R3-STAGE2A-20261205 records the separately authorized single S01 trial at source 081d92d6. S01 L1 PASS (313 complete fills); S02 L1 INCONCLUSIVE (102 fills, 1 exact-cut pair vs 60). S02/S03 zero enrollment. S01 Stage 2A ACCEPTED_EMPIRICAL_STAGE2A / L2_FAIL / BRANCH_1_NO_STRATEGY_CHANGE: WF mean -0.065854R, n=313, n_eff=203, marked drawdown 41.561R; no new eligible strategy. Distinct from closed v1.4 R2 and F2-B.

Counted trials M_global=20; cumulative DSR_INCREMENT=+1 relative to M=19. The increment occurred at ACCESS_GRANTED, not RESERVED; S01 subsequently COMPLETED. New engineering/documentation trial increment=0. HOLDOUT=LOCKED, B2=FROZEN, S9=DEFAULT_OFF, F2-B=CLOSED, economic_status=UNVALIDATED. Do not reset accounting to 19 or infer eligibility from software acceptance. No registry mutation in this sync; machine-readable registry remains the qualification authority. H4 original L2 prerequisite not met. Any new outcome-bearing comparator or exit variant requires fresh preregistration and applicable authorization.

## Wave B blind feasibility checkpoint (2026-12-06)

Sealed AGY-B Worker handoff PKG-V15-WAVEB-FIX-AND-BLIND-FEASIBILITY-20261206 at 295eb29 reports 273 tests passed and zero outcome prices, Holdout reads or trial increment. Independent delta QA pending in inspected handoff. SCI-EXIT-02 faithful B2 DEV/WF eligible 57/58, common four-arm valid cohort zero; B/D structurally valid zero. Forced-entry diagnostic B/D valid 5/394 and 7/475, not faithful B2 evidence. H2-A 12h DEV/WF 167/186, 24h 166/184; H2-B 11/18, WF6 empty. These are outcome-blind counts, not efficacy, independent sample count or qualification. S02-V2 comparator and Protocol V2 fixes delivered, no new trial. Do not change machine registry or grant runtime eligibility. M_global=20, cumulative DSR_INCREMENT=+1 from prior S01, engineering/blind sync increment zero. Original H1 S01 L2 FAIL and S02 L1 INCONCLUSIVE retained; original H4 conditional training deferred. Holdout locked, B2 frozen, S9 default-off and F2-B closed.

## Current v1.5 research decision snapshot — 2026-12-07

This is a narrative evidence update only; no machine-readable registry or Runtime eligibility was changed. Latest sealed N3 handoff reports M_global=29 and cumulative DSR_INCREMENT=+10 from M=19. Reconcile the global trial ledger before any future reservation. HOLDOUT=LOCKED, B2=FROZEN, S9=DEFAULT_OFF, F2-B=CLOSED and TRADE_MODE=DISABLED.

### Empirical dispositions

| Study | Result | Trial accounting |
|---|---|---|
| H1 S01 | L2_FAIL / NO_STRATEGY_CHANGE; WF mean net -0.065854R | M 19 -> 20 |
| H2-A 12h | L2_FAIL / NO_STRATEGY_CHANGE; WF mean net -0.2148R, marked DD 41.41R; 4/4 L2 criteria failed | M 20 -> 21 |
| SCI-EXIT-02 V2.1 | L2_FAIL / NO_STRATEGY_CHANGE; 53 common WF fills; arms A/B/C/D net -0.0487/-0.0588/-0.0448/-0.0589R | M 21 -> 24 |
| N2 funding carry | L2_FAIL / NO_STRATEGY_CHANGE; WF mean net -0.0935R, PF 0.448, 0/3 positive symbols | M 24 -> 25 |
| SCI-EXIT-04 | L2_FAIL / NO_STRATEGY_CHANGE; E0/E1/E2/E3 WF net -0.0445/-0.3476/-0.3618/-0.1786R | M 25 -> 28 |
| N3 XS momentum | L2_FAIL / NO_STRATEGY_CHANGE; WF mean net +0.0265R below +0.05R; L1WO -0.0098R | M 28 -> 29 |
| N2-HEDGED | HARD_KILL_AT_0_TRIALS; 3 WF episodes, all in WF1, versus 12 required | M unchanged |

The tested hypotheses are closed. Do not post-hoc tune or replay the same outcomes. These results do not change Frozen B2.

### Next candidate: FLOW_VOL_TREND_V1

Neon package commit b382d513c36c709ee744931e476de7ee304f5f92 passed a zero-trial L1 feasibility scan: 10 tests passed; taker-buy quote-volume completeness 100% (9,072/9,072); causal invariance 27/27; 39 opportunities under the worst-case 504h/21d lower-bound view; 3/3 symbols and 6/6 quarters. SHA256SUMS digest 57969995de9d400340df351a65501761e3ef370e005494f01d932973ceed7037. Sol independent QA is pending. L1_PASS supports a prospective Stage 2A proposal only; it is not an outcome result, alpha claim or trial grant.

H2-B (11 DEV / 18 WF, WF6 empty), S02-V2 and the SCI-04 exit/sizing blueprint remain secondary/design evidence. SCI-04 used zero trials and no code/data changes; its N3-first ranking is superseded by N3's L2_FAIL. The blueprint does not override Frozen B2.

### Wave B evidence status

Candidate 295eb297981a7755b081c111c724b53f7e4803ac retains the Worker-reported 273 passing tests and original blind-feasibility seal. Initial Sol Delta QA found signature-parameter binding and WF partition whitelist blockers. Neon later reported targeted closure (66/66 tests, 7/7 seal), but no final independent certification of blind runner/counter provenance was found. Keep source-fix closure separate from blind-feasibility certification; no actual leakage or Holdout read has been established.

### QA-RECEIPT-SOL-WEB-V15-DOUBLE-DELIVERY-20261207 summary & zero-trial SCI-05 remediation

Opposite-family independent QA (`QA-RECEIPT-SOL-WEB-V15-DOUBLE-DELIVERY-20261207`) audited the `FLOW_VOL_TREND_V1` L1 / `N2-HEDGED` Stage 0 package (`b382d513`) and the `SCI-04` report-only swarm, identifying four P1 correlation-sizing defects (`FLOW-CORR-01` signed negative-correlation zeroing, `FLOW-CORR-02` fallback hedge credit, `FLOW-CORR-03` exact `close_ms` return alignment, and `FLOW-CORR-04` fail-closed effective-matrix PSD and variance validation), two P2 specification/labeling items (`FLOW-F02` missing `barrier_window_1d` in `StrategySpec` / `spec_hash`, `FLOW-F03` explicit `OHLC Range-based Volume Profile Proxy` HVN label), and administrative provenance lookup `SCI04-F01` plus Trial Ledger V2 reconciliation (`M_global=29`, DSR `UNAVAILABLE_INSUFFICIENT_COMPATIBLE_MARKED_SHARPE_SUMMARIES`).

Offline zero-trial package `PKG-V15-SCI05-ALPHA-EFFICACY-LONG-HORIZON-RESEARCH-20261207` (`feat/v1.5-sci05-alpha-efficacy`, `0` empirical trials, `0` forward return/PnL reads, `HOLDOUT=LOCKED`, pending independent Sol QA) remediates `FLOW-CORR-01..04`, `FLOW-F02`, and `FLOW-F03` with exact before/after L1 signal parity (post-fix `spec_hash` `0d0298ad8809c120b718d9582be7bf5d7b85106c06f75e506ee142673a6b217a`, original L1 bundle `57969995...` untouched), locks the prospective `FLOW_VOL_TREND_V1` Stage 2A protocol (Trial `#30`, including standardized `daily_marked_sharpe_summary.json`), reconciles the on-disk Trial Ledger V2 snapshot (`M_global=20` SQLite plus `9` sealed post-H1 trials = `M_global=29`), and runs zero-trial pre-cut L1 screening across `S02-V2` (`L1_PASS` with `60.27%` tight-stop `<260 bps` warning), `CROWDING_EXHAUSTION_SWING_REV_V1` (`L1_PASS`, Rank #1 orthogonal candidate, `0.00%` same-direction overlap vs `FLOW`), and `VOL_COMP_FLOW_RELEASE_V1` (`L1_PASS`, deferred behind Trial `#30` due to `65.08%` same-direction co-firing overlap vs `FLOW`). No machine-readable registry mutation, trial reservation, or Runtime eligibility change occurred (`M_global=29`, `DSR_INCREMENT=0` for this package, `HOLDOUT=LOCKED`, `B2=FROZEN`, `S9=DEFAULT_OFF`, `TRADE_MODE=DISABLED`).

## 2026-12-07 — Evidence overlay, not a registry promotion

FLOW prospective protocol V2 and the canonical 29-count snapshot were delivered in `dd19c1b`. Trial #30 subsequently completed on `92080ea`, under a separate single-use grant recorded in its sealed handoff. Worker reports L2_FAIL / NO_STRATEGY_CHANGE: -0.0737R per treatment fill (80 fills); sole primary paired net MTM difference -0.054110R/day over 546 OOS days, 95% CI [-0.146901, +0.032665]. The non-selectable comparator is not a production candidate. Working-ledger evidence reports M=30, cumulative count increment +11 from M=19; the earlier canonical snapshot remains M=29. DSR is unavailable, not estimated. Independent review pending; no rerun or post-hoc tuning implied.

`CROWDING_EXHAUSTION_SWING_REV_V1` preparation `64bfe11` delivered synthetic verification and a prospective matched-control protocol; zero empirical trials and QA pending. The earlier Wave B counter-provenance review remains separate. No change to machine-readable registry, Frozen B2, runtime eligibility or Holdout state.

## 2026-12-07 — Independent Trial #30 and #31 dispositions

FLOW #30 `92080eaf` is independently ACCEPTED_OFFLINE for execution, L2_FAIL / NO_STRATEGY_CHANGE for efficacy. Close only this locked TBI variant; retain the non-selectable comparator as diagnostic evidence. The Crowding preparation and readiness delta `0de1e891` precede completed Trial #31 `f758480b`. Independent Sol accepted Trial #31 offline / L2_PASS (47/47 tests, 9/9 economic gates, 7/7 seals, 12/12 bootstrap reproductions). The price-only comparator and primary 95% interval crossing zero limit the inference; no B2 comparison, proven sustained alpha, or runtime eligibility is implied. Next proposed step: a frozen prospective Stage 2B shadow protocol. Counted ledger M=31, cumulative +12 from 19; DSR unavailable. Machine-readable registry unchanged.

## 2026-12-08 — S1/S2 QA qualification & DSR compatibility boundary

This is a narrative evidence and accounting update only; `configs/research_registry.json` (v0.3.12), Runtime eligibility (`OPPORTUNITY_ONLY`), Frozen B2, `S9=DEFAULT_OFF`, `TRADE_MODE=DISABLED`, and `HOLDOUT=LOCKED` remain unchanged. Canonical ledger `trial_ledger_v2_after_trial31.sqlite` (`SHA-256 8988bfc76be540d2a4cd48f0da6966b3643a1a3b30898db3039348ad63f60caf`) remains at **`M_global=31` / `DSR_INCREMENT=+12`**.

- **S1 (`f0478e06`) & S2 (`29dd9bba`):** Both zero-trial packages received `PARTIAL_ACCEPTANCE` under `QA-RECEIPT-SOL-WEB-V15-S1-S2-20261208` (`12/12` seals, `115/115` independent tests PASS). Shared contracts and `portfolio_risk_engine` are `ACCEPTED_OFFLINE`; Stage 2B capture activation remains `HOLD` pending `S1-F01..F04`.
- **Wave B Residual Audit (`295eb297`):** Recommended **`CLOSED_WITH_HISTORICAL_LIMITATIONS`** (preserve literal-counter, ephemeral-key, and cross-lineage `lot_step` disclosures; do not block unrelated new research).
- **DSR Conditional Computability & Trial #32 Readiness:** Two native-compatible marked-Sharpe summaries (`#30/#31`, annualized benchmark `1.1955`) plus one reconstructed legacy sensitivity summary (`#20`, `1.2182`) establish conditional DSR computability for Trial `#32` (small-k dispersion uncertainty retained; not a DSR pass). `VOL_COMP_FLOW_RELEASE_V1` (provisional) and `S02-V2-ATR-FLOOR` (independent alternative) remain `0`-trial candidates pending `S2-F01..F03` runner remediation and separate Owner authorization.

## 2026-12-08 — R2 readiness deliveries, no registry promotion

The S1-R2 capture delta `01d2cd2b` and the S2-R2 runner delta `d4b4dfaf` are sealed Worker deliveries pending exact-head independent QA. S2-R2 also delivers outcome-blind simulator preparation for `S02-V2-ATR-FLOOR`. Neither it nor `VOL_COMP_FLOW_RELEASE_V1` has run as Trial #32. The canonical count remains `M_global=31` (`DSR_INCREMENT=+12`); compatibility is conditional computability, not a DSR pass. Crowding Stage 2B stays default-off; no eligibility promotion, machine registry change, Holdout access or trade activation.


## 2026-12-08 — R2 independent QA and Trial #32 disposition

This later status block supersedes the preceding pre-run readiness snapshot for S1-R2, S2-R2, Trial #32, and trial accounting; the earlier dated record is retained as history.

This is a narrative evidence update only. The machine-readable registry remains v0.3.12, Runtime eligibility remains OPPORTUNITY_ONLY, HOLDOUT remains LOCKED, B2 remains FROZEN, S9 remains DEFAULT_OFF, and TRADE_MODE remains DISABLED. No candidate is promoted by this update.

- **S1-R2 capture remediation (01d2cd2b):** ACCEPTED_OFFLINE after independent cross-family QA. Two P2 limitations remain: capture timestamp provenance for F02 is incomplete, and HANDOFF.md is not listed in SHA256SUMS. Defer both to separately authorized Stage 2B shadow wiring; do not create separate microtasks.
- **S2-R2 runner remediation (d4b4dfaf):** PARTIAL_ACCEPTANCE. The 69/69 Worker tests and ruff pass; S2-F01 is closed. S2-F02 and S2-F03 remain two P1 findings at this exact revision. The downstream Trial #32 pre-outcome code commit 3d7d605d reports fixes for both and 17/17 tests; independent Sol WEB QA remains pending. The Trial #32 handoff reports provider-executed model/effort UNKNOWN.
- **Trial #32 Option B (S02-V2-ATR-FLOOR):** Worker handoff COMPLETE under the single-use Owner authority OWNER-AUTH-V15-S02-V2-ATR-FLOOR-TRIAL32-20261208. The sealed report disposition is L2_FAIL / NO_STRATEGY_CHANGE: 5/5 validity checks, 8/9 economic gates, with positive_quarters_ge_4_of_6 failed at 3/6. Primary DSR is 0.2081 at M_global=32; auxiliary sensitivity DSR is 0.2006. No post-hoc tuning or retry. Option A VOL_COMP_FLOW_RELEASE_V1 had zero outcome reads. Independent Sol WEB QA remains pending.
- **Accounting:** the Trial #32 ledger records M_global=32 and DSR_INCREMENT=+13 relative to M=19. The post-Trial-32 ledger SHA-256 is d8a436077cad4579ab1bd355ea4aef8d17d2b03932365987f680c357be3732d0. The seven-file evidence manifest verifies 7/7; SQLite integrity_check is ok and foreign_key_check returns zero rows.
- **Interpretation:** Trial #32 is a negative efficacy result and does not qualify S02-V2-ATR-FLOOR, change Frozen B2, promote the machine registry, or authorize a new trial. Stage 2B and any future trial remain separate Owner decisions.

## 2026-12-08 — Sol Trial #32 technical QA and new L1 screening evidence

This update supersedes the prior pending-QA status for Trial #32 only. Sol WEB receipt QA-RECEIPT-SOL-V15-TRIAL32-20261208 independently supports L2_FAIL / NO_STRATEGY_CHANGE and the 31 to 32 ledger transition on 3d7d605d. Full disposition is PARTIAL_ACCEPTANCE: S2-F02 remains P1, S2-F03 is closed within reviewed scope, and original pre-run authorization/independent signoff and actual executed family are not verified. The QA did not establish that the actual trial accessed Holdout or Option A outcomes. Primary DSR 0.2081 is a report value. No retry or registry change.

The local outcome-blind summary for PKG-V15-ORTHOGONAL-ALPHA-L1-SCREENING-20261208 reports L1_PASS for FUNDING_REGIME_FLIP_MOMENTUM_V1 (36 48-hour-debounced OOS events) and STRUCTURAL_COIL_TICKET_BREAKOUT_V1 (58). It reports a zero-trial L1 drop for the screened VOL_COMP_FLOW_RELEASE_V1 candidate. The screen reports zero counted trials and zero Holdout/outcome reads; exact source head, sealed handoff and independent QA are unverified. These are feasibility counts only, not efficacy, strategy eligibility or authorization for another trial. Machine registry unchanged; M_global=32 and DSR_INCREMENT=+13.

## 2026-12-08 — Evening research closeout and Hybrid ML direction

The negative Trial #32 result and ledger M_global=32 / DSR_INCREMENT=+13 remain unchanged. The downstream targeted F02 fix ab0a35e2 closes the two reproduced bypasses within scoped technical review (19 targeted tests, four sealed files); simulator raw-connection caller incompatibility remains. Original authorization and pre-outcome signoff not found on disk; actual provider execution family unverified. Do not repeat the trial.

Orthogonal screen 549d8353 (six verified seal entries, 7 targeted tests) is PARTIAL_ACCEPTANCE/HOLD, not efficacy. Retain DROP of the tested VOL_COMP_FLOW_RELEASE_V1 at zero trials (65.08% same-direction +/-24h overlap at 48h debounce); no #33. STRUCTURAL_COIL_TICKET_BREAKOUT_V1 reports 58/49 events at 48h/168h debounce over the exposed 546-day window, FUNDING_REGIME_FLIP_MOMENTUM_V1 36/31. These are Worker-reported feasibility counts. Sol technical review identified separate statement-cache/projection bypasses, funding interval continuity and hardcoded completeness problems; prior test passes do not supersede the findings. Corrected counts are not independent fresh OOS. No candidate promotion.

Owner chose practical data preparation in parallel with personal V6 release, followed by multi-mechanism Hybrid ML research. DATA-01/02 authorized and dispatched, no outcome-bearing trials. See [archived Hybrid ML V1 roadmap](archive/legacy/project/HYBRID_ML_ROADMAP.md). Registry v0.3.12 remains OPPORTUNITY_ONLY; B2 frozen; S9 default-off; Stage 2B separate grant; Holdout locked; trade disabled.

## 2026-12-09 — Hybrid ML data foundation delivered

DATA01 inventory, DATA02 R2 8daa587, DATA03 R2 bff3d95, DATA04 R2 fc1db68 and ML01 design are delivered. DATA03 R2 independent acceptance is cited by the downstream handoff; DATA04 R2 and ML01 await independent QA. The v2 feature store has 1,119 partitions and 2,815,152 rows, 65 registered features; active source and feature manifests match recorded hashes. These are engineering and design deliverables, not strategy qualification. ML-PILOT-01 (VOL_COMPRESSION_RELEASE_POOL_V1) is a proposed mechanism pool, not automatic revival of dropped VOL_COMP_FLOW_RELEASE_V1. ML-02A blind feasibility and ML-02B outcome-bearing pilot remain unauthorized. M_global=32; Holdout locked; registry eligibility unchanged; no Trial #33.

## 2026-12-09 — DATA-04 R2 acceptance and outcome-blind research progress

The prior pending DATA-04 R2 QA and proposed-only ML-02A statuses are superseded. Sol independently accepted fc1db68 offline; the v2 store is an engineering input, not an eligible strategy. Sol accepted ML-01 architecture offline and marked preregistration partial (M01-M04). Owner separately authorized two zero-trial tasks, mechanism-driven blind feasibility ML-02A and ML-native opportunity design ML-03A. ML-02A a995ca38 is Worker-delivered (13/13 seal, READY_FOR_OWNER_REVIEW), not independently accepted. ML-03A is RUNNING as checked in T3. Neither authorizes ML-02B, training, outcome access or Trial #33. M_global=32; DSR_INCREMENT=+13; machine-readable registry and Runtime eligibility unchanged.


## 2026-12-09 — Hybrid ML blind feasibility and Gate 2

Sol independently accepted the ML-02A cross-block sensitivity offline. This supports feasibility, not economic performance; retain the original 48h preregistration. ML-03A R1.1 is PARTIAL_ACCEPTANCE; the Owner authorized protocol-only Gate 2/R1.2 to fix the out-of-fold weighted quintile and fold aggregation contract. No training, label/outcome access, ML-02B or ML-03B/C authorization, Trial #33, or promotion. M_global=32 / DSR_INCREMENT=+13; Holdout locked and machine-readable eligibility unchanged.


## 2026-12-09 — ML-03A Gate 2 integrity revision

Independent Sol QA blocked R1.2 because the input contract did not enforce the complete expected event set. Owner authorized the R1.2.1 validator-only repair. T3 reports completion and the 5-file seal verified; 13 synthetic checks passed per Worker in both Python environments. Independent QA of R1.2.1 is pending. There is no observed efficacy, training, trial reservation, or registry promotion. M_global=32 / DSR_INCREMENT=+13; Holdout remains locked.


## 2026-12-09 — Hybrid ML scoped QA and pre-outcome holds

Sol's initial ML-02B and ML-03B QA dispositions are PARTIAL_ACCEPTANCE. The ML-03B review accepted the scoped ML-03A Gate 2 integrity repair and blind feasibility, not economic efficacy. R3 repairs are sealed at 79cea34 and 45ede88, pending independent QA. ML-02B holds before outcome because eligibility and exact ledger admission remain unresolved; ML-03C is separately unauthorized. Neither used new trials, real outcomes, or Holdout. M_global=32 / DSR_INCREMENT=+13; registry eligibility unchanged.


## 2026-12-09 — ML-03B offline acceptance and ML-02B R4 hold

Sol independently accepted ML-03B 45ede88 offline (104/104 tests). This accepts scoped offline implementation, not ML-03C or strategy qualification. Sol marked ML-02B R4 70c6f04 PARTIAL_ACCEPTANCE / HOLD_BEFORE_OUTCOME with one P1 synthetic ledger isolation finding and unresolved real admission prerequisites. No empirical outcome, training or new trial was recorded in these repairs. M_global=32 / DSR_INCREMENT=+13; Holdout and registry eligibility unchanged.

## 2026-12-09 — ML-02B R5 review and R6 delivery

Sol marked R5 28ab09b9 PARTIAL_ACCEPTANCE / HOLD_BEFORE_OUTCOME after finding one remaining synthetic ledger isolation issue. R6 75a6cbb is a sealed offline delivery (7/7) pending independent exact-head QA. This is not empirical admission or an efficacy result: trusted grant, eligible pilot slot and comparator readiness are separate. No Trial #33 or real outcome access was established; M_global=32, DSR_INCREMENT=+13, Holdout locked and registry eligibility unchanged.

## 2026-12-10 — ML-02B R6 acceptance and M2 preparation

Sol accepted R6 75a6cbb offline with 53 independent regressions and the prior P1 closed within the synthetic scope. M2 892ed3c (5/5 seal) provisioned two candidate slots in a derived ledger; neither provisioning nor the R6 receipt was a run grant. The later empirical results are recorded separately below.

## 2026-12-10 — Dual empirical pilots closed negative

Trial #33 (ML-02B, 228d811) and Trial #34 (ML-03C, ef66236) are counted and COMPLETED; M_global=34 / DSR_INCREMENT=+15. Sol accepted the negative results within scope and marked the full execution package PARTIAL_ACCEPTANCE. Both are FAIL_NO_STRATEGY_CHANGE. For #34, the replay followed the preregistered exit but immutable ledger metadata differs; append provenance rather than rewriting or rerunning. Neither trial qualifies a strategy or establishes superiority to production Frozen B2.
