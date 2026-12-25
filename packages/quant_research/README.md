# QUANT Research (Studio Workbench)

Offline, strictly causal research workbench for Binance USD-M strategies and
ABI-V4 portfolio export (`quant_research.studio` + `quant_research.step4`).
It runs without network credentials, live market endpoints, account data, or
order-routing paths, and enforces the sealed Final Holdout boundary
(`>= 2026-05-01T00:00:00Z`, Registry `v0.3.12`).

Historical Research 1.0/2.0 B2 diagnostics, CLI, and closed Swarm R1/R2/R2B/Batch1
campaigns are archived in Git history (`archive/research-1.0-v1.5-final`,
`archive/infra-1.0-v13-final`). Top-level `quant_research.exit_contract` and
`quant_research.registry` are retained as self-contained contract/registry
definitions.

## Package Layout

| Subpackage | Responsibility |
| --- | --- |
| `quant_research.studio.sdk` | Strictly causal panel/feature primitives (`causal_panel.py`, `primitives.py`), unified exit overlays (`exits.py`), strategy registry (`registry.py`, `reference.py`), frozen B1 hosts (`swarm_directional.py`), and active drop-in plugins (`plugins/spack1_*`, `plugins/spack2_portfolio.py`). |
| `quant_research.studio.data` | Point-in-time market panel admission, funding ledgers, and S2 exogenous daily feeds (`exogenous.py`, `market.py`, `panel.py`). |
| `quant_research.studio.engine` | Vectorized screening (`screen.py`), exact 5m replay & attribution bridge (`replay.py`, `evaluate.py`, `audit.py`, `diagnostics.py`). |
| `quant_research.studio.export` | ABI-V4 `PortfolioPluginV2` export and 0-diff research-vs-runtime J3 parity verification (`verify_portfolio_v2_parity.py`). |
| `quant_research.studio.compute` | Resource-guarded worker orchestration (`runner.py`), sealed result store (`store.py`), and strategy profile analyzer (`profiler.py`). |
| `quant_research.step4` | Sealed DEV data loader (`dev_loader.py`), PIT universe schedules (`universe.py`), and J3-sealed exact L3 simulator (`lanes/common/{l3_simulator,eval_harness}.py`). |

## Install and Offline Verification

```bash
python -m pip install --no-index --no-deps --no-build-isolation \
  -e packages/quant_transport -e packages/quant_core -e packages/quant_research

scripts/qa/run_offline.sh -m "not l2_golden" tests/studio/ -q
scripts/qa/run_offline.sh tests/step4/ -q
```
