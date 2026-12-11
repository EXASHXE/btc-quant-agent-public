# QUANT Research

Run a historical B2 diagnostic from local Binance USD-M Data Vision archives. The package uses the frozen `quant_core` B2 kernels and their default policy. It runs without network credentials, live market endpoints, account data, or order paths.

## R4 Research branch

`research/foundation` builds on the four-package Core Base. The Research package
comes from DATA-04 R2 at `fc1db6817dbf2c81453041db888d48cd0c66d7aa`. The S2-F02
shared-reader guard fix at `ab0a35e27b89c645e6cdb6f28c38a460f6f9d935` is in that
commit's ancestry and its changed package source is byte-identical there.

The shared research engine consists of the ingestion, store, projection,
interface, simulation, validation, and reporting modules above. DATA-04 feature
and dataset store code lives under `quant_research.ml_data`. It uses the Core
ABI for frozen B2 and causal market context.

### Closed trial and protocol modules

Existing import paths are retained so sealed commands and external replay
scripts can still resolve them.

| Surface | Modules |
| --- | --- |
| Trial #30 flow and volume trend | `flow_vol_trend.py`, `h2a_stage2a_runner.py` |
| Trial #31 crowding and exhaustion | `crowding_exhaustion_rev.py`, `crowding_stage2a_runner.py` |
| Trial #32 ATR floor | `trial32_candidate_prep.py`, `s02_v2_atr_floor_trial32_runner.py`, `s02_v2_comparator.py`, `s02_v2_atr_floor_simulator.py` |
| Closed H2, N2 and earlier protocol diagnostics | `h2_price_squeeze.py`, `h2_sweep_reclaim.py`, `n2_funding_carry.py`, `n2_stage2a_runner.py`, `sci05_alpha_candidates.py`, `protocol_v2_diagnostics.py` |
| Trial #33 ML-PILOT-01 and Trial #34 ML-03C | Sealed empirical lineage in the Owner's trial ledger. The DATA-04 source on this branch provides shared feature and dataset preparation. |

The sealed ledger records `M_global=34`. Research checks bind the v0.3.12
`OPPORTUNITY_ONLY` policy to its historical Git bytes and exercise ordinary
Research's holdout rejection on synthetic state. The holdout stays locked.

## Install and run

Use an isolated virtual environment with local setuptools and wheel. Install the research package with its matching RC1 dependencies.

```bash
python -m pip install --no-index --no-deps --no-build-isolation \
  -e packages/quant_transport -e packages/quant_core -e packages/quant_research
```

The CLI recognizes archive names such as `BTCUSDT-5m-2025-01.zip`, `ETHUSDT-fundingRate-2025-01.csv` and `SOLUSDT-metrics-2025-01-01.zip`. It accepts CSV and single-CSV ZIP formats. Supply `--symbol`, `--series` and `--frame` for nonstandard filenames. Supported kline intervals are 1d, 4h, 1h, 15m and 5m. Funding preserves original settlement times and declared intervals. Five-minute OI metrics are optional.

Generate and diagnose the three-symbol synthetic fixture from the repository root.

```bash
mkdir -p artifacts
demo="$(mktemp -d "$PWD/artifacts/stage2-demo.XXXXXX")"
python packages/quant_research/tests/fixtures/generate.py "$demo/input"
quant-research ingest-local --db "$demo/research.sqlite" --synthetic "$demo"/input/*.csv
quant-research manifest --db "$demo/research.sqlite"
quant-research backtest-b2 --db "$demo/research.sqlite" \
  --start-ms 1735689900000 --end-ms 1735696200000 \
  --registry "$demo/experiments.sqlite" \
  --output-json "$demo/baseline.json" --output-markdown "$demo/baseline.md"
quant-research report --input-json "$demo/baseline.json" --output-markdown "$demo/rebuilt.md"
cmp "$demo/baseline.md" "$demo/rebuilt.md"
```

Omit `--synthetic` for real local archives. Repeat `--symbol` to select a subset. Supply `--no-sensitivity` to skip the eight fee and slippage scenarios. The report command validates the JSON content hash before rendering Markdown. Output paths must be new so the CLI can preserve existing inputs and reports.

## Interfaces and point-in-time rules

| Module | Contract |
| --- | --- |
| `ingestion`, `records`, `data_store`, `manifest` | `ArchiveInput`, `ResearchStore`, immutable `MarketSlice` and `DatasetManifest`. The manifest includes file and normalized-series hashes, available-time spans, counts and internal gaps. Duplicate rows are idempotent and conflicting revisions roll back the batch. |
| `interfaces`, `registry` | `RegimeModule`, `FactorModule`, `EntryModule`, `ExitModule`, `ComposedStrategy`, immutable `StrategySpec` and `ExperimentRegistry`. Trials increment per dataset manifest across specs. |
| `baseline_b2`, `costs`, `simulator` | `BaselineB2`, `InstrumentModel`, `CostModel`, `SimulationConfig` and `Simulator`. The strategy spec binds the frozen policy and source hashes of the Core model, strategy, risk and engine modules. |
| `validation`, `metrics`, `report` | `SplitConfig`, `split_chronologically`, `calculate_metrics`, `run_cost_sensitivity`, `build_report` and `render_markdown`. |

All timestamps use UTC epoch milliseconds. Binance's inclusive kline close is stored as the exclusive completion boundary, one millisecond later, with `available_ms == close_ms`. Funding is available at its archived settlement time. Real OI retains its archived event timestamp and uses a modeled five-minute availability lag. Manifests record each series' availability basis. Reads expose only rows available by the decision cutoff. Requesting a future bar or supplying one to a slice raises `LookaheadError`. Decimal values are stored as text and evaluated in a fixed 40-digit Decimal context.

The B2 adapter declares 32 consecutive complete candles per interval. Other strategies can declare different per-timeframe counts. Insufficient available history fails before replay. It calls Core for the setup, current regime, independent 15m trigger, invalidation, grid geometry and risk plan. It emits the first eligible modeled intent per episode. The default fill uses the next completed 5m close. It can be canceled by expiry, a gap, the slipped entry band, structural invalidation, or a target touched before entry. The paired next-bar-open model uses the open known at entry and evaluates the same bar for a stop or targets. The comparison adds 5m and 10m delays and keeps a shared signal population. Canceled or suppressed entries contribute zero to per-signal expectancy. For an open position that hits stop and target in one bar, `CONSERVATIVE_STOP_FIRST` books the stop and counts the ambiguity. Stops use the adverse open when it gaps through the stop. Partial target fills, the holding horizon and the window end are modeled explicitly.

Funding settles at its archived event time against the position quantity then open. At a shared 5m boundary, exits based on the just-completed bar precede the settlement. New entries and boundary time exits follow settlement. Use the archived mark when available. Otherwise the most recent completed 5m close is the known proxy. The simulator rejects missing settlements inferred from archived cadence and missing 5m bars across a modeled open position. Archived settlement timestamps are preserved. Funding cost sensitivity uses 0×, 1× and 2× rates. Portfolio comparisons use fixed quantity, 100 USDT of initial planned risk or 1,000 USDT of slipped entry notional per trade.

## Authorized Data Vision acquisition

The explicit download command fetches monthly kline and funding ZIPs and available daily metrics ZIPs for BTCUSDT, ETHUSDT and SOLUSDT. The locked UTC acquisition interval is 2023-09-01 through 2026-11-01, with an exclusive end. It uses verified HTTPS, up to six in-flight transfers sharing one eight-request-per-second budget, and same-object SHA-256 verification against the official sidecar. It stops on a required archive failure, missing checksum for a published object, or unexpected archive schema. The JSON and Markdown profile record any blocker.

```bash
research="$HOME/.quant-research-data"
quant-research download --opt-in --authorization AUTHORIZE_DATA_VISION_DOWNLOAD --root "$research"
quant-research build-partitions --root "$research" --profile-json "$research/archive_profile.json"
quant-research diagnose-package2 --root "$research"
```

The download command profiles raw archives before ingestion. To profile an existing cache independently, run `quant-research profile-archives --root "$research"` with optional `--output-json` and `--output-markdown` destinations. The command also accepts individual local CSV or ZIP paths. The external root must be outside Git and operator runtime directories. The sealed store and its shared manifest are published read-only. The manifest records raw checksums, the split identity and the earlier-store reference for causal holdout warmup.

## Validation and interpretation

The locked split defines IS from 2023-11-01 through 2024-11-01, six successive three-calendar-month walk-forward windows from 2024-11-01 through 2026-05-01, and a final holdout from 2026-05-01 through 2026-11-01. All boundaries are midnight UTC. Score each development window after its 24h left embargo and before its 24h right purge. Earlier closed observations can warm up features. Each scored window begins flat and closes any remaining position inside the window.

The diagnostic command reads `dev_research.sqlite` and writes `b2_diagnostic.json` and `b2_diagnostic.md`. The ordinary backtest and sensitivity CLI also reject sealed-store files and requested windows overlapping the final holdout. Use `--partition IS` or `--partition WF1` through `WF6` for a locked window. For separate offline fixtures, `--split-config` accepts a list named `utc_boundaries` with ISO-8601 UTC timestamps ending in `Z`, and optional `purge_ms` and `embargo_ms`. The original fixed-duration millisecond split format also works with `train` and `walk-forward-N` partition names.

Bar finality uses the final archive version. The archives do not supply historical revision vintages or historical L2, bookTicker, index or instrument-filter snapshots. B2 therefore receives versioned filter assumptions and a closed-price quote, mark, index and reference-depth model. Sensitivities vary the realized fill slippage and fee schedule while the B2 planning policy stays frozen. Modeled maker fees carry no queue or fill guarantee. Without archive marks, funding cash flow uses the archived rate and a modeled price basis. Drawdown and daily risk ratios use realized cash flows and the configured starting equity. The output is a diagnostic and carries no Strict Research admission or economic-validation claim.

## Test commands

From the checkout root with the isolated development environment active.

```bash
scripts/qa/run_offline.sh packages/quant_research/tests
scripts/qa/run_offline.sh
```

The first command runs the Research suite. The second includes the Core Base regressions. The runner uses the checked-in oracle fixtures, the loopback-only audit hook and scratch space outside Git.

## Preregistered Track A evaluation

Run the complete offline research test suite and supply the passing JUnit XML to the evaluator.

```bash
quant-research evaluate-track-a --offline-test-results artifacts/stage2-p3a/research.xml
```

The evaluator binds to the accepted Package 2 report, development SQLite store and calendar split. It replays the frozen anchor against its Package 2 ledger and metric hashes in both execution modes. Track A shares the P3 registry at `/root/.quant-research-data/p3_experiments.sqlite`. The anchor uses zero candidate slots. Each candidate reservation binds a preregistered slot to one spec hash before replay. Execution, cost and censoring sensitivities reuse that slot.

The JSON and Markdown reports record paired walk-forward results, gate checks, and matched-signal attribution for the horizon ablations. They include the one-sided centered circular bootstrap using both trade blocks and five scored UTC-day portfolio blocks, and DSR with the completed-spec count and daily moments. The evaluation uses equal-risk R-space for ranking. Trail ATR looks back over the strategy's declared higher-timeframe history and updates only after a bar closes. The archive-based experiment carries no claim of realized performance.


## Combined Track B evaluation

Run all research, Phase 01, and Phase 02 tests offline and retain the collection logs and passing JUnit XML. Use the integrated branch to execute the preregistered Track B evaluation.

```bash
quant-research evaluate-track-b --offline-evidence-dir artifacts/stage2-p3c
```

The evaluator checks both accepted merge parents and the test evidence before reserving Track B slots. It uses the read-only development store and existing P3 registry. Its process audit denies sockets and access to the holdout and operator state. It replays T00 in both execution modes and verifies the accepted Package 2 hashes. The combined DSR section uses completed non-anchor trials in both tracks. The Track A report files and accepted registry rows remain unchanged.
