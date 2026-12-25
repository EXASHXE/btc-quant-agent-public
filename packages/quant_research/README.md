# QUANT Research

Run a historical B2 diagnostic from local Binance USD-M Data Vision archives. The package uses the frozen `quant_core` B2 kernels and their default policy. It runs without network credentials, live market endpoints, account data, or order paths.

The active research workbench lives under `quant_research.studio` (alongside the
retained `quant_research.exit_contract` definitions and B2 archive diagnostics).
Historical Research 1.0/2.0 trial modules (including the retired `ml_research`
and `ml_data` prototypes) remain preserved in Git history and the
`archive/research-1.0-v1.5-final` tag.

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

## Validation and interpretation

The locked split defines IS from 2023-11-01 through 2024-11-01, six successive three-calendar-month walk-forward windows from 2024-11-01 through 2026-05-01, and a final holdout from 2026-05-01 through 2026-11-01. All boundaries are midnight UTC. Score each development window after its 24h left embargo and before its 24h right purge. Earlier closed observations can warm up features. Each scored window begins flat and closes any remaining position inside the window.

Backtest and sensitivity reject sealed stores and windows overlapping the final holdout. Use `--partition IS` or `--partition WF1` through `WF6` for a locked window. For separate offline fixtures, `--split-config` accepts a list named `utc_boundaries` with ISO-8601 UTC timestamps ending in `Z`, and optional `purge_ms` and `embargo_ms`. The original fixed-duration millisecond split format also works with `train` and `walk-forward-N` partition names.

Bar finality uses the final archive version. The archives do not supply historical revision vintages or historical L2, bookTicker, index or instrument-filter snapshots. B2 therefore receives versioned filter assumptions and a closed-price quote, mark, index and reference-depth model. Sensitivities vary the realized fill slippage and fee schedule while the B2 planning policy stays frozen. Modeled maker fees carry no queue or fill guarantee. Without archive marks, funding cash flow uses the archived rate and a modeled price basis. Drawdown and daily risk ratios use realized cash flows and the configured starting equity. The output is a diagnostic and carries no Strict Research admission or economic-validation claim.

## Test commands

From the checkout root with the isolated development environment active.

```bash
scripts/qa/run_offline.sh packages/quant_research/tests
scripts/qa/run_offline.sh
```

The first command runs the Research suite. The second includes the Core Base regressions. The runner uses the checked-in oracle fixtures, the loopback-only audit hook and scratch space outside Git.
