#!/usr/bin/env bash
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
export PYTHONPATH="$PWD/packages/quant_agent_bridge/src:$PWD/packages/quant_core/src:$PWD/packages/quant_transport/src:$PWD/packages/quant_research/src"
python3 -m pytest -o addopts='' -q   tests/phase02/test_v611_advisory_v3.py   tests/phase02/test_v611_production_route.py   tests/phase02/test_v15_client07_workspace.py   tests/phase02/test_v15_client05_sol.py   tests/phase02/test_v15_client05_premium.py
ruff check   packages/quant_agent_bridge/src/quant_agent_bridge/advisory_v3.py   packages/quant_agent_bridge/src/quant_agent_bridge/ai_workspace.py   packages/quant_agent_bridge/src/quant_agent_bridge/client05_interaction.py   packages/quant_agent_bridge/src/quant_agent_bridge/feishu_sender.py   packages/quant_agent_bridge/src/quant_agent_bridge/hermes_runs_client.py   packages/quant_agent_bridge/src/quant_agent_bridge/outbox.py   infrastructure/feishu-relay/run_feishu_production_gateway.py   tests/phase02/test_v611_advisory_v3.py   tests/phase02/test_v611_production_route.py
python3 -m py_compile \
  packages/quant_agent_bridge/src/quant_agent_bridge/advisory_v3.py \
  packages/quant_agent_bridge/src/quant_agent_bridge/ai_workspace.py \
  packages/quant_agent_bridge/src/quant_agent_bridge/client05_interaction.py \
  packages/quant_agent_bridge/src/quant_agent_bridge/feishu_sender.py \
  packages/quant_agent_bridge/src/quant_agent_bridge/hermes_runs_client.py \
  packages/quant_agent_bridge/src/quant_agent_bridge/outbox.py \
  infrastructure/feishu-relay/run_feishu_production_gateway.py \
  tests/phase02/test_v611_advisory_v3.py tests/phase02/test_v611_production_route.py
python3 -m json.tool infrastructure/feishu-relay/advisory-v3.example.json >/dev/null
git diff --check
