#!/usr/bin/env bash
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
export PYTHONPATH="$PWD/packages/quant_agent_bridge/src:$PWD/packages/quant_core/src:$PWD/packages/quant_transport/src:$PWD/packages/quant_research/src"
python3 -m pytest -o addopts='' -q tests/phase02/test_v611_advisory_v3.py tests/phase02/test_v611_production_route.py tests/phase02/test_v15_client07_workspace.py tests/phase02/test_v15_client05_sol.py tests/phase02/test_v15_client05_premium.py
