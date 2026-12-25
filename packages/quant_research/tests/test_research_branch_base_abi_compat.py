"""Bind the Research branch to the pinned Core Base and sealed registry policy."""

import json
from hashlib import sha256
from importlib.resources import files
from pathlib import Path

import pytest
from quant_research._common import ResearchError
from quant_research.baseline_b2 import BaselineB2
from quant_research.data_store import SEALED_APP_ID, ResearchStore

from quant_core.collector import WARM_BARS

FROZEN_B2_KERNEL_SHA256 = {
    "model.py": "715852ceb94ff4e1fd3ee0b5537ded4eb530f21f55167f188e8e4e6039657c24",
    "engine_v1.py": "0ccc53ccf59ded97f22f971ead5e9261b36ca500f2b7898c712fc199b5ad9d65",
    "strategy_v1.py": "03c8d10aef11661d486433cff151de58b8a85bfd3e088bc23b0fc53c319238ae",
    "risk_v1.py": "dbc95782cff5b8cdcd3cea95c7c20c968e68e12d0293c7579ccde9a1560456e2",
}
REGISTRY_SHA256 = "018c46a34cc960dc53d53e96768d11ede39e5d973fd25175cbdaee240d170334"


def test_frozen_core_base_kernels_and_warmup_abi():
    core = files("quant_core")
    installed = {
        name: sha256(core.joinpath(name).read_bytes()).hexdigest()
        for name in FROZEN_B2_KERNEL_SHA256
    }
    assert installed == FROZEN_B2_KERNEL_SHA256
    assert dict(BaselineB2().spec.parameters["frozen_kernel_sha256"]) == installed
    assert WARM_BARS == 32


def test_registry_policy_and_ordinary_research_holdout_lock(tmp_path):
    registry = Path(__file__).with_name("fixtures") / "research_registry_v0.3.12.json"
    raw = registry.read_bytes()
    assert sha256(raw).hexdigest() == REGISTRY_SHA256
    policy = json.loads(raw)
    assert policy["registry_version"] == "v0.3.12"
    assert policy["runtime_maximum_stage"] == "OPPORTUNITY_ONLY"
    assert policy["final_holdout"] == "SEALED"

    # A synthetic header marked as sealed must be rejected before SQLite opens it.
    header = b"SQLite format 3\0" + bytes(52) + SEALED_APP_ID.to_bytes(4, "big")
    sample = tmp_path / "renamed-sealed-fixture.sqlite"
    sample.write_bytes(header)
    with pytest.raises(ResearchError, match="SEALED_FINAL_HOLDOUT"):
        ResearchStore(sample).manifest()
    assert sample.read_bytes() == header
