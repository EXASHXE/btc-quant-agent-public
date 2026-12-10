# Advisory V3 — output, budget and publication contract

The program owns authoritative state, publication generation, evidence references,
freshness, request lifecycle and delivery. The LLM supplies concise interpretation.

## Surface and visible-copy limits

| Scope/state | Summary chars | Whole visible chars | Default route |
| --- | ---: | ---: | --- |
| MARKET / aggregate | 100 | 240 | FAST on 4h aggregate or owner request |
| INSPECTION / NO_SETUP | 60 | 120 | ZERO routine; FAST on request or material shift |
| INSPECTION / qualified | 90 | 240 | FAST; STRONG on meaningful conflict/request |
| CANDIDATE / WATCH | 80 | 180 | FAST new/material event; reuse when unchanged |
| CANDIDATE / EXECUTABLE | 100 | 240 | FAST; STRONG on priority/conflict/request |
| STRONG expanded | 100 | 500 | bounded background |
| INVALID | 50 | 80 | deterministic; historical review only on request |
| SOURCE_BLOCKED | 40 | 60 | deterministic diagnostic |

Character limits apply to model-authored claim text plus deterministic numeric
values rendered by QUANT. JSON keys, schema labels, evidence IDs/refs, hashes,
request IDs and other structural envelope bytes do not count as visible copy.

## Separate token scopes

- `REQUEST`: before invocation, estimate `estimate_tokens(actual_prompt) + exact_instruction_overhead` and compare with the FAST/STRONG request input budget (4,096 / 8,192). Record `request_input_tokens` with scope `REQUEST`.
- `HERMES_SESSION`: after invocation, record actual session input, output and total from `session_model_usage`, including auxiliary tasks. These values must never be compared with the request-level input budget.
- Default Hermes session cap is 32,768 total tokens. An optional `max_hermes_session_input_tokens` may impose a separate session-input cap.
- `input_tokens_scope` and `output_tokens_scope` must identify the actual source. V3 provider counters use `HERMES_SESSION`; visible-copy tokens are separately measured from claim `text` fields.
- `title_generation` and other auxiliary calls are reported separately by task, with their call counts, input/output tokens and costs. Aggregate cost includes main and auxiliary calls; do not merge auxiliary identity into the primary inference identity.

## JSON envelope and structural limits

FAST visible-copy token budget remains 512; STRONG remains 1,024. A separate measured JSON-envelope allowance applies: FAST 640 tokens, STRONG 768 tokens. This allowance covers only the required structured envelope; it does not increase the visible-copy budget. Raw JSON is additionally bounded to 16,384 bytes. The runtime rejects envelope overflow, malformed JSON, extra fields/text, binding mismatches and invalid claim structure.

Every claim's `refs` array must contain 1–5 unique evidence IDs. `numeric_refs` may contain only exact IDs from `numeric_dictionary`, and every numeric ref must also be cited by a claim. The renderer supplies exact numeric values; the model must not invent them.

## Publication and identity binding

Request and response echo all binding fields exactly, including `request_id`, `snapshot_id`, `scope`, `core_status`, `tier`, `skill_version`, actual `skill_sha256`, `publication_generation`, `knowledge_version`, `policy_version` and `evidence_digest`. A new complete Radar publication has a unique generation. V3 consumes only a READY manifest whose expected and completed symbol sets match and whose symbols share one `source_publication_sha256`.

The runtime verifies executed provider/model from Runs runtime identity and read-only Hermes `state.db` evidence. Requested identity is never substituted for executed identity. Per-request tool-disable is not supported by the inspected Runs API; therefore a complete Runs event replay and state.db tool/approval evidence are mandatory. Any tool call, approval, missing isolation evidence or ambiguous physical session prevents VERIFIED.

## Routing and operational behavior

Runtime routes: ZERO deterministic, FAST standard synthesis, STRONG complex conflict or priority. Analysis eligibility is distinct from execution eligibility. Routine 5m/quote updates do not trigger LLM calls; 1H/15m material events, new opportunity/trigger/invalidation and changed economics can trigger. Critical deterministic alerts never wait for AI. Deduplicate by surface, evidence digest, strategy/skill/policy version, actual Skill SHA and model tier; reuse only current compatible results.

Output includes the binding metadata, thesis, supporting and contradictory evidence, continuation/invalidation scenarios, watch conditions, limitations and numeric refs. No direct card JSON. Fact fabrication, wrong evidence, unapproved strategy promotion, invented probabilities or status override are hard failures. Distinguish stale analysis, model unavailable, verification failed, provider ACK and updated card.

## Quality rubric

Factual accuracy 25%, incremental analysis 25%, counterevidence 20%, strategy fit
15%, concise clarity 10%, calibrated uncertainty 5%. Evaluate on held-out product
evaluation fixtures and non-holdout public historical snapshots; this is not a
trading-strategy performance trial.
