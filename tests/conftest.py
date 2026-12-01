"""Configure the unified offline suite and its Python subprocesses."""

import os
from pathlib import Path

import offline_qa
import pytest

TESTS = Path(__file__).resolve().parent
ORACLE = TESTS / "fixtures/v080_oracle"
AUDIT_HOOK = TESTS / "phase01/qa_hook"


def pytest_configure(config):
    if Path(offline_qa.__file__).resolve() != AUDIT_HOOK / "offline_qa.py":
        raise pytest.UsageError("The repository loopback audit hook is required")
    offline_qa.install()

    for name in (
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
        "http_proxy", "https_proxy", "all_proxy",
        "QUANT_LIVE", "QUANT_YES", "B5_ENABLED", "SSLKEYLOGFILE",
        "BINANCE_API_KEY", "BINANCE_API_SECRET",
    ):
        os.environ.pop(name, None)

    os.environ["PYTHONPATH"] = os.pathsep.join(map(str, (AUDIT_HOOK, ORACLE)))
    os.environ.setdefault("B2_ACCEPTED_B1_DB", str(ORACLE / "b1_demo_fixture.sqlite"))


def pytest_sessionstart(session):
    # Package 2 creates a sealed synthetic partition inside pytest's scratch directory.
    os.environ["QUANT_QA_SYNTHETIC_ROOT"] = str(session.config._tmp_path_factory.getbasetemp())
