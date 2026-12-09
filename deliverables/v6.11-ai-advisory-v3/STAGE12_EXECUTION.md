# Stage 1/2 execution record

## Stage 1 — close non-blocking implementation friction

1. Replaced broad Unicode numeric-character rejection with scoped numeric-claim detection. The verifier now permits common Chinese prose containing numeral characters while continuing to reject unbound numeric claims with units, percentages, multipliers, counts and fractions.
2. Added regression fixtures for ordinary Chinese words and quantitative claims.
3. Resolved the reported Ruff diagnostics across all touched files. Final Ruff run: clean.
4. Replaced blind exception swallowing in Feishu patch/update paths with type-only warning logs; provider payloads and credentials are not logged.

## Stage 2 — connect automatic market review producer

1. Added configurable default-off auto settings to the existing V3 gateway config: poll interval, periodic trigger and material trigger.
2. Connected the producer to the existing Feishu ingress workspace tick. The ingress service tick runs independently of user callbacks; the advisory observer itself is rate-limited by poll_interval_seconds (default 15 seconds).
3. Added a five-symbol aggregate publication signature. It tracks Core status, structure bucket, direction, daily tone and WATCH/EXECUTABLE episode identity. No per-candle or per-symbol model fan-out is introduced.
4. Added aggregate routing:
   - New 4H tick → periodic MARKET review.
   - Material status/structure/direction/daily-tone/episode change → material MARKET review.
   - Both conditions → one aggregate review, STRONG when horizon conflict is present.
   - No material or periodic trigger → ZERO/no provider call.
   - INVALID/SOURCE_BLOCKED → deterministic explanation and ZERO/no provider call.
5. Added a durable watermark with compare-and-swap semantics. The publication watermark and optional durable system job are committed atomically. Duplicate publication, concurrent watermark race and clock regression are fail-closed.
6. Added strict SYSTEM principal serialization/deserialization. Automatic jobs never impersonate a Feishu user or use a fabricated message identity.
7. Reused the existing durable CLIENT05 review ledger and worker slot. Automatic/manual jobs share daily budget, request dedup and compatible-result reuse. Per-symbol cooldown rows are shared; a recent manual request suppresses automatic work. Explicit manual intent may override cooldown but updates the same cooldown rows.
8. Reuse requires identical evidence, model, tier, limits, skill digest and provider fingerprint. In-flight identical work is attached as WAITING_REUSE. Recovered system jobs recompute the fingerprint before provider invocation to reject changed runtime configuration.
9. System jobs persist verified output in the existing ledger and mark delivery NOT_REQUIRED; they do not invent a human Feishu callback. User-facing automatic publication/notification is not claimed by this increment.

## Verification

- 101 targeted pytest tests passed.
- Ruff, py_compile, example JSON parse and whitespace checks passed.
- Tests use fixture backends. No real Hermes provider call, live Feishu API, provider ACK, production service restart or production activation was performed.

## Exact implementation delta

- Previous candidate: b90bf9264c3095acdea80ccefe71bab680a78fca
- Stage 1/2 implementation commit: cf64d2c8d68c71726d1e5eabb520eab7a0724ff0
- Production base: c84ca117923b08ffbbbd7d4a3254e4206184cc72
- Ten files changed in the Stage 1/2 implementation commit; see the full branch WRITE_SET.
