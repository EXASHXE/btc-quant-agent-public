# Offline advisory quality and regression evidence

## Evidence classification

All tests in this report use authored fixtures or inherited synthetic test inputs. Fixture GENUINE tags exercise publication/evidence binding logic; they are not proof of live exchange provenance. No holdout, private user data, real model output, or live provider response was consumed.

## Contract and product fixtures

Covered:
- Routine NO_SETUP and aggregate MARKET review with no-opportunity behavior.
- WATCH admission without execution eligibility; EXECUTABLE Core state preservation without promotion.
- INVALID and SOURCE_BLOCKED deterministic compact explanations / ZERO routing.
- Conflicting daily and intraday horizons, cross-symbol divergence, symbol-universe expansion and material episode transitions.
- Closed 4H volume proxy and unavailable-not-zero semantics.
- Funding/OI divergence with exact numeric dictionary binding and source limitations.
- Missing coverage/evidence and unavailable-only observations.
- Invalid evidence IDs, numeric fabrication, status upgrade, wrong schema/version, output budget and length rejection.
- Chinese prose containing 一般、一定、一直、第一、十分、进一步 remains admissible; unbound quantitative claims (Arabic and Chinese numerals with units/quantifiers) remain fail-closed.
- Native Hermes Runs request assembly, ZERO-tier rejection and per-request/session nonce separation.
- Three-surface original-card mock ACK/revision paths, dedup, stale navigation and ambiguous receipt recovery.
- Automatic watermark seeding, duplicate publication suppression, atomic watermark+job admission, strict SYSTEM identity, shared daily cap/cooldown, compatible-result reuse, in-flight dedup and offline end-to-end automatic market review.
- Existing production gateway and CLIENT05/CLIENT07 regression.

## Latest execution

- Targeted pytest: 101 passed in 3.47s.
- Ruff on all touched Python modules/tests: All checks passed.
- py_compile, example JSON config parse and git diff --check: passed.
- The test suite exercises mocked backends only. It does not establish genuine provider quality, actual provider/model availability, provider-side sandbox isolation, live Feishu PATCH ACK, or live delivery.

## Qualitative rubric (not scored against real model output)

Independent scoring rubric remains:
- Factual accuracy: 25
- Incremental analytical value: 25
- Counterevidence: 20
- Strategy fit: 15
- Concise expression: 10
- Uncertainty calibration: 5

Hard failures: fabricated facts, invalid evidence bindings, unsupported numeric claims, or Core state upgrades. Do not calculate a real-provider score from fixtures. Existing fixture prose is useful for contract regression but is not a substitute for blinded model evaluation.

## Remaining evaluation work

- Run independently authored real-provider scenarios only after explicit Owner approval of provider/model, budget and runtime isolation.
- Verify semantic factual accuracy and incremental value against permitted public history; keep holdout locked.
- Verify live original-card PATCH/provider ACK and revision reconciliation on all three surfaces in a separately authorized staging environment.
- Complete the Radar public-history path integration dependency before production release.
