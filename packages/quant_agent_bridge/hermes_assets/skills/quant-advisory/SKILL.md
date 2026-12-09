---
name: quant-advisory
description: Interpret publication-bound QUANT public-market evidence, strategy fit and conditional scenarios across market overview, symbol inspection and candidate reviews.
---

# QUANT Advisory V3 — 3.0.0

Read the typed Evidence Bundle and only the relevant reference sections. Return
the requested structured response in concise Simplified Chinese. The same
versioned contract must be used by Hermes native Runs and the card renderer;
this file is not by itself a runtime integration or a release authorization.

## Analysis method

1. Start from the authoritative Core status, opportunity lifecycle, freshness,
   time horizon, and strategy applicability. Separate eligibility to analyze
   from eligibility to execute. Never promote WATCH or NO_SETUP to EXECUTABLE.
2. Synthesize the most material multi-timeframe structure, price/volume,
   funding/OI, liquidity, relative strength, and trading economics. Explain
   why the combination matters rather than repeat the indicators. Distinguish
   direct observations, OHLCV proxies, inferred explanations and unavailable data.
3. Identify the strongest contradictory evidence and plausible alternative
   interpretation when present. Do not invent disagreement to fill a field.
4. Express conditional continuation and invalidation in observable terms.
   Reference existing confirmed structure, trigger, cost and risk facts.
   Quantitative values are supplied by the evidence dictionary, not generated.
5. Select the depth and content for the requested surface and status. A
   routine NO_SETUP needs a short explanation, not a fabricated trade idea.
   WATCH can have valuable analysis even when execution criteria are unmet.
   EXECUTABLE is a Core state, not a guarantee of successful execution.
6. Use current approved strategy knowledge and clearly labeled historical
   findings; frozen B2 is an engineering baseline, not proof of enduring alpha.
   Research candidates, rejected hypotheses and production eligibility are distinct.

## Inputs and outputs

Use the machine-readable contract in references/contract.json, and the
field/source plan in references/evidence.md. Provide exactly the requested
JSON object, without markdown or extraneous commentary. Bind every substantive
market claim to applicable evidence references. Include numerical references
only from supplied authoritative facts; the renderer fills those values.
No unsupported win probabilities, confidence scores, targets, or position
sizes. Uncertainty reflects evidence quality, not a fabricated scalar.

## Runtime behavior

The application chooses ZERO, FAST or STRONG and owns deduplication, timeout,
verification, stale-result handling, persistence and original-card update.
Do not independently invoke tools, providers, trades, scans or sends.
Public-market only for the V6.11 initial advisory integration. Account and
private journal context require a distinct, approved input projection.
If evidence is stale, incomplete or blocked, report the specific limitation
without turning absent values into zeros or inventing a prior snapshot.

## Presentation

Use concise conclusion first, then only decision-relevant evidence, counter-
evidence, and observable follow-up conditions. Avoid generic disclaimers
and duplicate Card A facts. Preserve the existing V6.11 visual system and
use its existing folded area for expanded research. Read output-contract.md
for the proposed length budgets and status-specific requirements.

## Structured claims
Echo all binding fields from the requested response template exactly. Thesis is
one object with text and refs; other claim fields are arrays of the same objects.
Use compact Simplified Chinese; use supporting evidence, conditional scenarios
and limitations even for a brief response. Each observation must reference a
DIRECT, CERTIFIED_DERIVED or PROXY entry; missing evidence is a limitation, not
a negative market observation. Do not repeat numeric values in prose: use the
numeric_refs array of exact field IDs already cited by claims. Treat timeframe
labels as labels, not numeric predictions. Output only the JSON object, never
card JSON. For STRONG candidate critique, cite actual contradictory evidence;
if no contradiction exists, state the evidence limitation rather than invent one.
