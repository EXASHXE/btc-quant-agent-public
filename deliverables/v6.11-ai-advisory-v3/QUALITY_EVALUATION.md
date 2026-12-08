# Offline product quality evidence

All inputs in this test are authored fixtures or inherited synthetic test
inputs. GENUINE tags in fixtures exercise binding logic, not actual market
data. No historical or holdout dataset was consumed.

Covered executable assertions:
- Routine NO_SETUP, WATCH, executable, invalid and missing-source branches;
  five-symbol aggregate, divergent symbol regime, missing coverage.
- Closed 4H volume proxy, unavailable rather than zero; funding/OI divergence
  with exact numeric dictionary reference; invalidation ZERO bypass.
- Invalid evidence ID, unavailable-only observation, numeric fabrication,
  status upgrade, wrong schema version and length rejection.
- Three surface original-card mock ACK, dedup, stale navigation and ambiguous
  ACK recovery; native Runs request assembly and ZERO rejection.
- Existing production route and CLIENT05/07 regression.

Qualitative fixture assessment (worker, not independent):
Routine no-setup fixture is concise and avoids inventing a trigger but generic.
Funding/OI fixture explains the contrast and refrains from interpreting it as
incremental buying; it gives a conditional follow-up and source limitation.
Cross-symbol/horizon tests primarily establish evidence and route validity;
they do not establish quality of actual generated critique. Watch and
executable fixtures test lifecycle preservation, not realized profitability.
Counterevidence and conditional sections exist, but reference existence alone
does not prove semantic accuracy.

Independent rubric: fact accuracy 25; incremental value 25; counterevidence
20; strategy fit 15; clarity 10; uncertainty 5. Fabricated facts, invalid
binding, Core promotion are hard failures. Do not calculate a provider score
from these mock results. Additional conflict-horizon and source-failure
quality fixtures, plus authorized real model evaluation, are required.
