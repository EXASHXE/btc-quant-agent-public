# Advisory V3 — output and triggering contract

Initial, adjustable design defaults, not a released production policy.
The program owns authoritative state and version metadata, evidence references,
freshness and task/delivery lifecycle. The LLM supplies concise interpretation.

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

Runtime routes: ZERO deterministic, FAST standard synthesis, STRONG complex
conflict or priority. Analysis eligibility is distinct from execution eligibility.
Routine 5m/quote updates do not trigger LLM calls; 1H/15m material events,
new opportunity/trigger/invalidation and changed economics can trigger.
Critical deterministic alerts never wait for AI. Deduplicate by surface, evidence
digest, strategy/skill/policy version and model tier; reuse only current compatible
results. Initial budgets: FAST input 4,096/output 512 tokens; STRONG input
8,192/output 1,024 tokens. Proposed background deadlines 10s/30s, subject to
actual Hermes contract changes and measured latency; callback remains immediate.
Daily budget must be configurable, preserve existing provider constraints.

Output: request/snapshot IDs, scope, authoritative status echo, tier echo, thesis,
supporting and contradictory evidence, continuation/invalidation scenarios,
watch conditions, limitations and numeric references. Each evidence item carries
its source refs. No direct card JSON. The renderer supplies exact numbers.
Fact fabrication, wrong evidence, unapproved strategy promotion, invented
probabilities or status override are hard failures. Distinguish stale analysis,
model unavailable, verification failed, provider ACK and updated card.

Quality rubric: factual accuracy 25%, incremental analysis 25%, counterevidence
20%, strategy fit 15%, concise clarity 10%, calibrated uncertainty 5%.
Evaluate on held-out product evaluation fixtures and non-holdout public historical
snapshots; not a trading-strategy performance trial.

V3 claims use {text, refs}; all response binding metadata are echoed exactly.
Numeric refs are identifiers, never model-supplied values.
